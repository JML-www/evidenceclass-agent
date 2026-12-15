# 11 · 「暂无数据」诊断：为什么上传图片后指标全为空

> 现象：上传一张图片，参与度／注意力／互动／任务参与全部「暂无数据」，
> 提示「模型识别到的行为标记（专注、低头、举手、讨论、分心）全部为 0」，
> 但证据有 1 条：「教室里有学生坐在课桌前」。

---

## 一、结论：不是崩溃，是分母缺失

指标全是 `None`，链路本身没有报错。原因是一条**设计上正确的拒绝**：

```
frame_metrics:
  total = frame.visible_student_count      → None（模型没给人数）
        ?? frame.estimated_total_students  → None
        ?? fallback_total                  → 0（courseInfo.studentCount）
  safe_percentage(numerator, 0)            → None（分母 ≤ 0 不算百分比）
```

`safe_percentage` 在分母 ≤0 时返回 `None`，不是 `0.0`。**这是 null-not-zero 在生效**：
没有人数就没有比率，系统拒绝编一个分母出来。

所以「暂无数据」在语义上是正确的：**当前证据不足以计算比率**。

---

## 二、但用户看到的解释文字是错的

界面说「行为标记全部为 0」，实际是两个不同的原因被混成一句：

| 真实原因 | 界面说法 |
|---|---|
| `visible_student_count` 为 `null`（**分母缺失**） | 「行为标记全部为 0」 |
| 行为计数确实为 0 | 同上 |

**分母缺失和行为为零是两件事**，前者无法计算比率，后者可以算出 0%。
把两者合并成一句，用户会以为「识别能力不足」，而真正的问题是「没给人头数」。
这条提示需要拆开——已列入待办，未改。

---

## 三、已修：无指标时不再给行动建议

原实现 `build_actions` 对每条规则**无条件**生成建议，即使 `currentValue` 为 `None`。
所以你看到：

```
参与度：暂无数据
行动建议：Add a structured participation turn with an explicit response window.
```

**建议没有任何测量支撑**，且挂着 `evidenceIds[:3]` 的前几条证据——这正是本项目声称
要阻止的「无证据支撑的结论」。函数自己的 docstring 还写着
"no action claims an unobserved improvement"，代码与文档矛盾。

**已改**：`metrics[metric] is None` 的规则不生成建议；`actionId` 保留原规则序号，
避免两张报告的编号因跳过而错位。

新增 5 条测试：`tests/unit/engine/test_actions_without_metrics.py`。

---

## 四、未修的核心缺口：两条感知路径没有合并

这是「工作还没做完」的实质。仓库里现在有**两套并行**的感知链路：

| 路径 | 产出 | 谁在用 |
|---|---|---|
| **旧路径** `runtime._publish_perception_result` | `VisionObservation`（focused / hand_raised / …）→ 直接喂引擎 | **你现在跑的就是这条** |
| **新路径** `AgentGraph` + `ObservationBackend` | 六标签（raise_hand / standing / …）→ 需要桥接才能进引擎 | 图编排用，尚未接进 worker 的指标链 |

### 六标签能映射的不多

本次新增 `packages/agent_runtime/label_bridge.py` 把这件事显式化：

| 六标签 | 引擎字段 | 状态 |
|---|---|---|
| `raise_hand` | `hand_raised` | ✅ 直接映射 |
| `reading_or_writing_visible` | `head_down_reading_or_writing` | ✅ 直接映射 |
| `group_discussion_visible` | `discussion` | ✅ 直接映射 |
| `teacher_patrolling_visible` | `patrolling`（布尔） | ✅ 直接映射 |
| `standing` | — | ⚠️ 无对应，报告为 unsupported |
| `teacher_at_podium` | — | ⚠️ 无对应（"站在讲台"≠"在讲授"） |
| `focused` | — | ❌ **六标签里没有这个来源** |
| `distracted` | — | ❌ **六标签里没有这个来源** |

### 必须写进论文的一句话

> **六标签通道单独存在时，无法支撑「专注率」与「异常率」。**
> 这两个指标需要扩展标签集，或换一个观测来源。

这不是实现漏洞，是词表设计的必然结果。承认它比事后被审稿人问出来好。

---

## 五、要让你的上传产出真实数字，还差两步

| 步骤 | 依赖 | 现在能不能做 |
|---|---|---|
| **A. 给分母**：用检测器提供 `visible_student_count` | 你的 YOLO 源码树 | 接口已就绪（`docs/planning/10`），缺源码树 |
| **B. 把六标签接进 worker 的指标链** | 无（纯代码） | 可以，但**要先决定 focused/distracted 怎么办** |

### B 的决策点

三个选项，选一个我就能动手：

1. **接受缺失**：`focus` 与 `abnormalRate` 恒为 `None`，报告明说"本通道不产出专注度"。
   最诚实，代价是指标表少两行。
2. **扩展词表**：在六标签里加 `appears_off_task_visible` 之类。
   代价：命中立项书的「不推断注意力」禁区，需要你确认口径。
3. **只用旧路径**：继续让 VLM 直接给 `focused`，六标签只做交叉核对。
   代价：旧路径依赖 0.8B 模型的能力，而它目前给不出人数。

**我的建议是 1**。理由：方案 2 会碰「不推断注意力」这条你自己划的红线；方案 3 已经被
实测证明不可靠。方案 1 只损失两行指标，但保住了整篇论文的立论。

---

## 六、另外两处待修（不影响判断，但影响体验）

1. **`courseInfo.studentCount` 把未知写成 0**（`runtime.py:272` 的 `or 0`）。
   报告里会显示"学生数 0"，而实际是"没识别出人数"。属于同类 null-not-zero 违规。
2. **界面提示文字**要把「分母缺失」和「行为为零」拆成两句，否则用户永远猜不到真因。
