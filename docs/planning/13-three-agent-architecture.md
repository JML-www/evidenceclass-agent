# 13 · 三智能体架构：契约、装配点、你的方法挂在哪

> 这份文档的作用：把「三个智能体」从描述变成**可检查的代码契约**。
> 对应实现：`packages/agent_runtime/architecture.py`。

---

## 一、三个角色与权限边界

| 角色 | 吃什么 | 产什么 | 可调模型 | **可写数字** | 代码位置 |
|---|---|---|---|---|---|
| **观测者** observer | 帧 / 音频 / 转写 | `ObservationRecord` | ✅ | ❌ | `detector_backend` / `model_backends.ModelVisionBackend` |
| **计算者** calculator | `ObservationRecord` | 证据 / 指标 / 建议 | ❌ | ✅ | `packages/evidence_engine`（`EvidenceEngineService`） |
| **受限表述者** narrator | 证据 / 指标 / 约束 | `Conclusion` | ✅ | ❌ | `model_backends.ChatReportNarrator` 或**你的方法** |

三条边界是整个立论的支点：

1. **计算者是唯一能写数字的角色。** 它不调模型，所以同一批观测永远得到同一个数。
   这是「可复现」的来源。
2. **观测者不写数字。** 它只说「看到了什么」。一旦让它写比率，数字就失去确定性来源，
   校验门也无从判断该不该存在。
3. **表述者不写新数字。** 它只把已有数字翻译成句子，每句都要挂到证据上。
   放宽这一条，「无证据不发布」就只剩一句口号。

**为什么这个划分能防住你刚遇到的那个问题**：0.8B 模型把 `focused` 填成 `visible_student_count`
的副本时，它是在**观测者**的位置上写了计数。按契约那是越权——观测者不该产出计数。
框架现在能做的：
- 拒绝（若把计数也纳入"数字"）→ 会让整条链路不可用；
- 或标记（现状：写进 limitations 说明这是模型自评）。

真正的解法是让**计算者**从观测自己算出计数，而不是让模型报数——这正是 YOLO 通道的位置。

---

## 二、数据流

```
素材 ──▶ ① 观测者 ──▶ ObservationRecord（带时间戳/资产引用/局限）
                            │
                            ▼
                     ② 计算者（确定性）
                            │
              ┌─────────────┴─────────────┐
              ▼                           ▼
        evidence（证据行）          metrics（指标，缺分母则 None）
              │                           │
              └─────────────┬─────────────┘
                            ▼
                     ③ 受限表述者 ──▶ Conclusion（文本 + 引用的 evidence_ids）
                            │
                            ▼
                     校验门（16 类检查）
                            │
              ┌─────────────┴─────────────┐
              ▼                           ▼
          发布产物                  拦截 → NEEDS_HUMAN_REVIEW
```

校验门在**表述者之后**，不是之前或之内。理由：门要检查的是「句子是否被证据支撑」，
所以在有句子之后才检查。

---

## 三、你的科研结论生成方法怎么挂

只需要实现**一个方法**：

```python
from packages.agent_runtime import (
    Conclusion, ConclusionRequest, build_agent_stack,
)

class MyResearchGenerator:
    name = "my-research-method"

    def generate(self, request: ConclusionRequest) -> Conclusion:
        # request.metrics      : dict[str, float | None]  只含标量指标
        # request.evidence     : list[EvidenceRef]        evidence_id + fact(可能为空)
        # request.constraints  : list[str]                你注入的约束
        return Conclusion(
            text="……",
            evidence_ids=[e.evidence_id for e in request.evidence],
            metric_keys=["focus"],
            limitations=["单帧样本，不代表整节课"],
        )

stack = build_agent_stack(
    observer=my_yolo_backend,          # 你的 YOLO
    calculator=None,                   # 默认确定性引擎
    generator=MyResearchGenerator(),   # ← 你的方法
)
graph = AgentGraph(tools=stack.tools)
```

**不需要改图、不需要改注册表、不需要改 worker。** `GeneratorNarrator` 会把你的
`generate` 适配成既有的 `ReportNarrator` 协议。

### 输入为什么只有这么点

`ConclusionRequest` 刻意**只给标量指标和证据 id**，不给完整引擎结果。
原因：给了完整结果，表述者就会去引用中间值，而那些中间值的口径与校验门不同，
等于制造必然被拦的输出。约束同理——它由你注入，而不是隐含在我们代码里。

---

## 四、当前完整度（诚实标注）

| 环节 | 状态 |
|---|---|
| 三角色契约 + 装配入口 | ✅ **本文件对应实现已完成**（10 条测试） |
| 观测者：接口 + 两个后端（VLM / 检测器） | ✅ 接口完备；**检测器缺 yolov7 源码树** |
| 计算者：确定性引擎 | ✅ 首两批正确性缺陷已修 |
| 表述者：接口 + 扩展点 | ✅ `ConclusionGenerator` 已就绪，**等你接方法** |
| 校验门 | ✅ 已接问答与报告两条链路 |
| **三者在生产链路里串起来** | ❌ **未完成（P0-2）**：`runtime.py` 仍先跑图、再在图外干真活 |

最后一行是当前唯一的架构级缺口。契约和装配点已经就绪，但 worker 还没按
「观测者 → 计算者 → 表述者 → 校验门」的顺序调用它们，而是走历史遗留的
`_publish_perception_result` 单函数流程。

---

## 五、下一步（顺序不可换）

1. **P0-2：把生产链路改成走装配好的 stack。**
   `_publish_perception_result` 里的观测、计算、表述三段分别改为调用
   `stack.observer` / `stack.calculator` / `stack.narrator`，产物写入仍留在 worker
   （这是刻意边界：写产物要对象存储与 job 行）。
2. 你的方法接进 `generator=`，跑一次真实素材，确认结论被正确引用并过门。
3. 检测器通道接上（等 yolov7 源码树），让计数由计算者得出而非模型自报。
4. 删 `langgraph_runtime.py`，双轨合一。
