# 08 · 待你决策的三件事（接口已就绪）

> 你问「现在需要我提供什么」。答案是：**暂时什么都不用给**。
> 三个决策点都已在接口后面隔开，现在可以先搭完；等你要跑真实数据时再填。
> 本文档列出每一处**填在哪、填什么、不填会怎样**。

---

## 一、基底大模型

**填在哪**：`.env.local` + `packages/model_gateway/catalog.py`

| 项 | 说明 |
|---|---|
| 适配器 | 已写好 4 个：`GlmAdapter`（智谱）、`OpenAICompatibleAdapter`（通用）、`LocalQwen35Adapter`（本地）、`FakeModelGateway`（离线占位） |
| 契约 | `interfaces.py` 的 7 个 Protocol：Chat / Vision / StructuredVision / ASR / OCR / Embedding / Reranker |
| 你要给的 | 厂商 + 模型名 + API Key（或本地权重路径）+ 预算上限 |

**不填会怎样**：`runtime_bootstrap.py` 抛 `CapabilityUnavailableError`，任务直接失败。这是刻意的——不会静默退化成假模型（第一批已修）。

**还需要你决定的一件事**：付费模型的**每 token 单价**。不填时金额上限自动关闭（`cost_usd` 记 `None`），系统仍会限制调用数与 token 数，但**不会限制花钱**。若你希望有硬预算，必须给单价。

---

## 二、YOLO

**填在哪**：实现一个 `ObservationBackend`，传给 `build_perception_registry(backend=...)`

```python
class ObservationBackend(Protocol):
    name: str
    def observe_frames(self, request: ObserveFramesRequest) -> ObserveFramesResult: ...
    def transcribe_audio(self, request: TranscribeAudioRequest) -> TranscribeAudioResult: ...
```

**你现有的权重**：`yolov7\YOLOv7\runs\train\CrowdHumanYOLOv7\exp\weights\best.pt`
类别是 `{0: head, 1: full body, 2: visible body}` —— **CrowdHuman 行人检测，不是课堂行为模型**。

因此这个后端现在只能填两种东西：

| 能做的 | 不能做的 |
|---|---|
| `visible_person_count`（人数） | `raise_hand` / `standing` / `reading_or_writing_visible` 等行为标签 |
| 区域分布（front/middle/back） | 教师/学生角色区分 |

**六标签的映射建议**（写进论文的通道矩阵）：只映射能做的，其余显式标「该通道不支持」——**不要为了凑满六个而强行映射**，那张表本身就是审稿人看的方法论证据。

**不填会怎样**：`NullObservationBackend` 返回 `observed=False` + 限制说明。图照常跑完，但 `state.evidence_ids` 为空，`gate` 保持 `None`（未校验）。

---

## 三、结论生成约束

**填在哪**：`packages/agent_runtime/verifier.py` 的 `CHECK_CODES` / `check` 分支

现状：**16 类检查已实现**，前 8 类对应立项书承诺的「八类确定性检查」（`REQUIRED_CHECK_CODES`）。

| 你要决定 | 影响 |
|---|---|
| 是否增删检查类目 | 增：写进 `CHECK_CODES` + 实现分支 + 补对抗用例。减：**不建议**，会被审稿人问「为什么去掉这条」 |
| 封闭观测词表是否仍是六标签 | 词表在 `media_pipeline/vision.py:ALLOWED_LABELS`，是设计约束，不是能力短板 |
| 是否允许「建议」类内容 | **建议从结论里剥离**：要么模板化规则，要么标注「教师自主决策参考，非系统结论」 |

**表述器的约束**（`ReportNarrator`，尚未绑定）：接收已算好的数字与证据 ID，**不得产生新数字**。校验门会兜底，但懂约束的表述器被拦截率低得多。

**不填会怎样**：`NullNarrator` 不产生草稿 → `gate=None`（未校验）。**这比产生一个假通过要好**。

---

## 四、当前进度对照（2026-11-12）

| 层 | 状态 |
|---|---|
| 契约与确定性引擎 | ✅ 完成，第一批正确性缺陷已修 |
| 工具注册表 | ✅ 5 → 7 个动作已注册，节点全部走注册表 |
| 编排图 | ✅ 8 个节点已接真实执行；`publish_report` 仍归 worker（刻意） |
| 校验门 | ✅ 已接进 `verify_claims`，实测能拦截 |
| 续跑语义 | ✅ resume 目标改由 checkpoint 携带 |
| 预算 | ⚠️ 图内已共享 tracker；worker 侧尚未传入真实额度 |
| **基底模型** | ⏸ **等你** —— 未绑定，结果全为显式空 |
| **YOLO 通道** | ⏸ **等你** —— 未绑定，`observed=False` |
| **表述器** | ⏸ **等你** —— 未绑定，`gate=None` |

**结论：现在可以继续搭，不阻塞。** 三个待定项只影响「有没有真实数字」，不影响「结构对不对」。
