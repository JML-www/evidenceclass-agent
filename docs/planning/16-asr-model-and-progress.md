# 16 · ASR 位置、本地基底模型、加载耗时与三智能体进度

> 回答四个问题：ASR 加在哪、Qwen3.5-0.8B 能不能先顶上、为什么每次加载都慢、
> 界面上为什么看不出三个智能体在协作。

---

## 一、ASR 属于「观测者」，不是独立智能体

三智能体契约（`packages/agent_runtime/architecture.py`）：

| 角色 | 能调模型 | 能写数字 |
|---|---|---|
| 观测者 observer | ✅ | ❌ |
| 计算者 calculator | ❌ | ✅ |
| 表述者 narrator | ✅ | ❌ |

**ASR 是观测者的一条感知通道**，和视觉观察并列：

```
观测者
├── 视觉：ModelVisionBackend / DetectorObservationBackend → 六标签 / 人数
├── 语音：AsrPipeline → 转写文本          ← ASR 在这里
└── 文字：OcrPipeline → 板书/投影文字
```

它**不写任何指标**，只产出证据（`source_type = asr_transcript`），证据再交给计算者。
这正是契约要防止的事：转写文本里出现「大概七成学生在听」这种话，也不能变成数字。

### 代码位置

| 层 | 文件 | 作用 |
|---|---|---|
| 适配器 | `packages/model_gateway/funasr.py`（`FunAsrHttpAdapter`） | HTTP 调 FunASR 服务 |
| 协议 | `packages/model_gateway/interfaces.py::AsrModel` | 任何 ASR 只要实现 `transcribe` |
| 流水线 | `packages/media_pipeline/audio.py`（`AudioExtractor` / `EnergyVadChunker` / `AsrPipeline`） | ffmpeg 抽音轨 → VAD 分段 → 转写 |
| 装配 | `apps/worker/runtime_bootstrap.py::build_asr_model()` | 读 `FUNASR_BASE_URL`，未配则返回 `None` |
| 落证据 | `apps/worker/runtime.py::_publish_speech_evidence()` | 逐段写 `EvidenceItem` |

### 换一个 ASR 要改哪里

只需要**实现 `AsrModel` 协议**并在 `build_asr_model()` 里返回它。可选两条路：

1. **继续走 HTTP**：把新服务的响应包成 `AsrModel.transcribe`（像 `FunAsrHttpAdapter` 那样）。
2. **本地权重**：在 `packages/model_gateway/` 新增一个 adapter，注意它必须返回带时间戳的分段，
   否则证据无法定位回视频位置。

**不要**把 ASR 塞进 `LocalQwen35Adapter`：那是**多模态理解**模型，不是语音识别模型，
它没有音频编码器。让它「顺便转写」等于让它编造转写结果。

未配置时行为是**跳过并如实记账**：发 `job.speech.skipped` 事件，视频分析只产出画面证据，
界面明确写「未启用语音」，而不是拿空转写凑数。

---

## 二、Qwen3.5-0.8B 可以顶上，但要认清它顶的是哪一块

权重实证（`E:\PYPJ\models\Qwen3.5-0.8B`）：

```
architectures = ["Qwen3_5ForConditionalGeneration"]
vision_config = {depth: 12, hidden_size: 768, ...}
image_token_id = 248056
总大小 1.77 GB
```

**是真多模态**：有视觉塔，不是纯文本模型套个壳。所以它可以同时充当：

| 用途 | 可行性 | 备注 |
|---|---|---|
| 文本（写结论、回答追问） | ✅ | 已实测可跑 |
| 视觉（六标签观察） | ⚠️ 能跑，但契约满足率低 | 见下 |
| ASR（语音转写） | ❌ | 没有音频编码器 |

### 视觉这一块的历史实测

`docs/planning/09` 记过 0.8B 的行为：`focused` 会直接抄 `visible_student_count`，
实际是「默认所有人专注」。所以**可以用它跑通链路，但不能用它产出论文数据**。

这条界线要守住：模型能跑 ≠ 结果可用。跑通链路用它是合理的；写论文时该换成
YOLO 计数通道或付费视觉模型。

### 怎么切过去

`.env.local`：

```
LOCAL_QWEN_MODEL_PATH=E:\PYPJ\models\Qwen3.5-0.8B
```

然后在设置页把**视觉模型**和**文本模型**都选「本地 Qwen（离线）」。
未配置时会直接抛 `CapabilityUnavailableError`（P0-5 已修），不会静默退回占位模型。

### 逐帧视觉：0.8B 现在能过契约了（2026-11-13 修）

原先 `observe_structured` 把**整份 JSON Schema**（含 `$defs`）塞进 prompt。实测 0.8B 直接
把 schema 抄回来当答案：

```
{"$defs": {"ObservableLabelCount": {...}}}     ← 它回答了「schema 长什么样」
```

改成给一个**本身合法**的填空样例（`_skeleton_for`）后，契约 2/2 通过。中间踩了三个坑，
都不是模型的问题，是提示的问题：

| 坑 | 现象 | 原因 |
|---|---|---|
| 抄 schema | 返回 `$defs` 本体 | 机器产物当成了说明 |
| 抄字段清单 | `labels` 变成枚举字符串数组 | 枚举列出来像「可选值列表」 |
| 只列看到的标签 | `labels` 仅 2 条，被判不合格 | 契约要求六条齐全，样例只放了一条 |
| 零计数声称区域 | 全条报 `unknown or zero count cannot claim a visible region` | 样例给 `count: 0` 配 `regions: ["front"]` |
| 空证据/空局限 | `evidence`/`limitations` 少于 1 条 | 样例给了 `[]` 和 `[""]`，本身违约 |

**现在的实测数字**（同一张 11.8 KB 课堂图，CPU）：

| 项 | 值 |
|---|---|
| 加载权重 | 9–11 秒（预热后；冷启动 45 秒） |
| 单帧观察 | **31–40 秒** |
| 契约通过 | **2/2** |
| 输出里的行为计数 | **大多为 null**（它倾向于照抄样例的空值） |

结论：**0.8B 能用来验证链路通不通，不能用来产出数据。**

- 45 分钟视频按 10 帧算 ≈ 5–7 分钟纯推理；
- 计数基本为 null ⇒ 指标算不出（`hand_raised` 为 null ⇒ 互动率无数据），报告仍是「暂无数据」；
- `evidence`/`limitations` 很可能是样例里的占位句，入库后一眼可辨（`<...>`）。

**要「跑通并看到数字」，用「确定性占位」视觉模型更快**：输出固定、契约合法、
证据标 `fixture.v0.1`，60 秒内能跑完图→引擎→门→产物全流程。

---

## 三、加载耗时：实测数据与已做的两处改动

2026-11-13 本机实测（CPU，`torch 2.9.0+cu126` / `transformers 5.15.1` / `accelerate 1.14.0`）：

| 动作 | 耗时 |
|---|---|
| 冷加载权重（含 import torch） | **45.7 秒** |
| 同进程第二次加载 | 6.9 秒 |
| 一次 48 token 的生成 | 3.8 秒 |

**结论：慢在加载，不在推理。** 一次任务真正花在生成上的时间只有几秒。

### 已有机制（不是这次新加的）

`apps/worker/runtime_bootstrap.py` 本来就有 `_cached_adapter`，按
`(provider, model, capability)` 缓存适配器。所以**同一进程内只加载一次**，
第二个任务起就不再付 45 秒。

### 这次补的两处

| 改动 | 修的是什么 |
|---|---|
| 缓存键纳入 `LOCAL_QWEN_MODEL_PATH` | 原来只按 provider/id 缓存，换了权重路径仍拿旧模型——现象是「换了模型但输出没变」 |
| 新增 `warmup_models()`，由 `EVIDENCECLASS_WARM_MODELS=1` 触发 | 把 45 秒挪到**服务启动**，第一个任务不用再等 |
| 本地加载记日志（耗时 + 路径） | 「慢」要有据可查，而不是靠感觉 |

### 仍然慢的情况

- 每次重启服务 → 付一次 45 秒。想避免就开 `EVIDENCECLASS_WARM_MODELS=1`。
- 每帧一次生成：一张图几秒、一帧视频几秒，N 帧线性叠加。
- `device_map="auto"` 在有 GPU 的机器上会走 GPU；纯 CPU 时这是主要成本。

**真要更快只有两条路**：换更小的模型 / 换付费云端模型（把加载成本外包给厂商）。
缓存能省掉重复加载，但省不掉第一次。

---

## 四、三智能体进度：原来的进度条是假的

### 原来为什么只看得到「完成」

对话页的「执行过程」只渲染 **job 事件**（`job.frames.skipped` / `job.artifacts.published` …），
而这些事件是整个任务的粗粒度事件。三个智能体在图上逐个节点跑，**没有任何一条事件说
「现在是谁在干活」**。

更根本的问题：生产链路里 `graph.run()` 拿到的是空 context，节点全部走「没有输入」分支。
即使把节点名显示出来，也只会看到一串「跳过」——那不是进度，是空转的证据。

### 这次做了两件

**1. 图真的开始干活（P0-2 阶段 2）**

```
观察（worker，读存储/调模型）  →  graph.run(带 payload 与草稿)  →  发布
```

`compute_metrics` 现在真的算指标、`verify_claims` 现在真的过校验门。
测试 `tests/unit/worker/test_graph_wiring.py` 锁住：payload 一给，证据就必须非空、
`state.gate` 就必须非 None。

**2. 每个节点开始执行时发一条事件**

`AgentGraph.run(on_node=...)` 新增钩子；worker 把它转成
`agent.node.started` 事件，payload 带 `role`（observer / calculator / narrator / gate）
与中文 `label`。

界面上执行卡片多了一条**角色条**：

```
执行过程                                       三智能体协作
┌─────────┬─────────┬─────────┬─────────┐
│● 观测者  │● 计算者  │○ 表述者  │○ 校验门  │
│  已完成   │  进行中   │  待命    │  待命    │
└─────────┴─────────┴─────────┴─────────┘
```

每条步骤后面也带角色小标签，能看出「这一步是谁做的」。

### 刻意没做的事

**没有发「节点成功」事件。** 只有「开始」。节点成功与否由终态事件
（`job.succeeded` / `job.needs_review` / `job.failed`）说明。

理由：中间过程做预言，一旦预言和真实执行不一致，用户看到的就是假的进度——
而这套系统的全部价值在于「说的和做的一致」。前端也不按节点名推算角色，
角色只从后端 payload 来，避免两处各写一份映射表然后逐渐漂移。

### 还没做的

- `publish_report` 仍归 worker，所以角色条里「校验门」常常停在「已参与」而不是「已完成」。
- `transcribe_audio` / `observe_frames` 这两个**图内节点**仍是空壳：真实观察在 worker 的
  观察阶段做完了。所以角色条上「观测者」的完成，指的是 worker 阶段的工作，
  图内那两个节点只是记账。这一点在 P0-2 阶段 4 会合并。
