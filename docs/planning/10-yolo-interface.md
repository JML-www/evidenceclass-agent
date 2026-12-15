# 10 · YOLO 通道接口说明（你换 yolov7 时看这份）

> 方案 A 已落地。接口做完了，**现在缺的只是你的源码树**。
> 你换模型时**不需要改这个仓库的任何代码**，只需要提供一个函数或一个目录路径。

---

## 一、两层结构

```
ObjectDetector（检测器）      ← 你说"哪有什么框"，与课堂语义无关
      ↓
DetectorObservationBackend   ← 把类别映射成六标签词表，这里做诚实性约束
      ↓
ObservationBackend 协议       ← 与 VLM 通道同一个接口
      ↓
build_perception_registry(backend=...) → 图节点调 observe_frames
```

**关键点**：`ObjectDetector` 完全不知道"课堂观察"是什么。它只返回
`Detection(class_name, confidence, x1,y1,x2,y2)`，坐标归一化到 0..1。
换成任何模型只要满足这个方法即可。

---

## 二、三种接法，按省事程度排序

### 接法 1：`CallableDetector`（**最省事，推荐**）

你已有的推理代码原样包一层，不改我们的代码：

```python
from packages.media_pipeline.detector import CallableDetector
from packages.agent_runtime.detector_backend import (
    LabelMapping, build_detector_backend,
)

def my_infer(image_bytes: bytes):
    # 你的 yolov7 预处理 + 推理 + NMS
    return [
        {"class_name": "raise_hand", "confidence": 0.91,
         "x1": 0.1, "y1": 0.2, "x2": 0.3, "y2": 0.5},
        # ...
    ]

detector = CallableDetector(my_infer, name="yolov7-custom",
                            class_names=["raise_hand", "standing"])
backend = build_detector_backend(detector, LabelMapping(
    label_for_class={"raise_hand": "raise_hand", "standing": "standing"},
    person_classes=frozenset({"person"}),
))
registry = build_perception_registry(backend)
```

### 接法 2：`UltralyticsDetector`（`.pt` 能被 ultralytics 读时）

```python
from packages.media_pipeline.detector import UltralyticsDetector
detector = UltralyticsDetector(r"path\to\best.pt", confidence_threshold=0.25)
```

需要 `pip install ultralytics`（当前环境**未安装**）。yolov7 官方权重通常不能被
ultralytics 直接读，见接法 3。

### 接法 3：本地 yolov7 源码树（你要走的路）

```powershell
.venv\Scripts\python.exe scripts\smoke-detector.py `
  --weights "..\yolov7\YOLOv7\runs\train\<你的实验>\exp\weights\best.pt" `
  --yolov7-repo "..\yolov7\YOLOv7" `
  --image "runs\_archive\stage5-visual-trials\trial_01.png" `
  --person-classes "full body,visible body"
```

脚本会调 yolov7 的 `attempt_load`，按 `model.names` 打印类别名与检测结果。

---

## 三、当前卡在哪（我实测过）

```
yolov7\YOLOv7\  只有 data\ 和 runs\
                缺 models\ utils\ cfg\ —— 源码树不在
```

所以现在跑会得到：

```
detector unavailable: ...\yolov7\YOLOv7 不是完整的 yolov7 源码目录：
缺少 ...\yolov7\YOLOv7\models\experimental.py。
请把 yolov7 官方仓库（含 models/、utils/、cfg/）指向 --yolov7-repo；
若只有权重文件，请改用 ultralytics，或用 CallableDetector 包装你自己的推理函数。
```

**你要做的**：把 yolov7 官方仓库（含 `models/`、`utils/`、`cfg/`）放到某个目录，
把路径给我或自己填进 `--yolov7-repo`。权重已经在，源码补上就能跑。

---

## 四、类别映射表（六标签封闭词表）

把检测器类别映射到下面六个之一，**映射不上的不要硬凑**：

| 六标签 | 含义 | 典型检测器类别 |
|---|---|---|
| `raise_hand` | 举手可见 | raise_hand / hand_up |
| `standing` | 站立可见 | standing |
| `reading_or_writing_visible` | 读书写字可见 | — （检测器很难给） |
| `group_discussion_visible` | 小组讨论可见 | — （群体交互，检测器难） |
| `teacher_at_podium` | 教师位于讲台区 | teacher / person@讲台区 |
| `teacher_patrolling_visible` | 教师巡视可见 | — （需跨帧轨迹） |

### 现有 CrowdHuman 权重只能做计数

类别是 `{head, full body, visible body}`，**一个行为标签都对不上**。所以：

```python
LabelMapping.counts_only(frozenset({"full body", "visible body"}))
```

结果是：`labels=[]`（不出任何行为标签）、`visible_person_count=N`、
`label_counts={}`。**这是诚实的形状，不是缺陷。**

---

## 五、三条硬约束（代码强制，不是约定）

| 约束 | 违反时 |
|---|---|
| 映射目标必须在六标签词表内 | 构造时 `ValueError` |
| 同一类别不能既是 person 又是 label | 构造时 `ValueError`（会重复计数） |
| 类别名与检测器声明不一致 | 不报错，但在 `limitations` 里列出，且该标签恒为 0 |

第三条刻意不抛错：新 checkpoint 常带多余类别，为此让服务起不来不划算；
但**必须让你看见**，否则一个永远为 0 的标签会被当成"确实没发生"。

---

## 六、诚实的两种"零"

这是整个通道最容易被误读的地方，所以代码里分开表达：

| 状态 | 表达 | 含义 |
|---|---|---|
| 检测器跑了，这类**没检出** | `label_counts[x] = 0` | "这个模型、这个阈值下没检出" |
| 图像解不开 / 模型抛错 | 该帧**没有记录**，原因进 `limitations` | "没观测" |
| 全部帧失败 | `observed=False` | 整条通道没产出 |

并且每条记录都强制带一句 caveat：

> counts are detections by `<detector>`; a missed detection is indistinguishable
> from a true zero at this threshold

**这句话要原样进论文的诚实边界章节。** 漏检和真零在单帧上不可区分，这是检测器通道的固有局限，不是实现问题。

---

## 七、测试覆盖（18 条，`tests/unit/media/test_detector_backend.py`）

| 类别 | 覆盖 |
|---|---|
| 解码 | data URI、路径、非法 base64、文件不存在 |
| 映射 | 词表外标签拒绝、person/label 重叠拒绝 |
| 计数通道 | 不出行为标签、`visible_person_count` 正确 |
| 零语义 | 空检出 = 观测到了零，不是未观测 |
| 行为通道 | 逐类计数、映射类为零显式记录、未映射类进 limitations |
| 失败 | 单帧失败跳过并保留原因、逐帧独立检测 |
| 脱敏 | base64 不写进记录（`inline:image/png:<sha12>`） |
| 闭环 | 注册表 → `observe_frames` → 后端；跨工作区请求被拒 |
| 可替换性 | `CallableDetector` 包任意函数；`ultralytics` 缺失时报可操作错误 |

全部用假检测器，**不依赖 torch，CI 可跑**。

---

## 八、下一步

1. **你把 yolov7 源码树放好** → 我跑 `smoke-detector.py` 验证真实权重。
2. 验证通过后，把 `build_perception_registry(backend=detector_backend)` 接进 worker 组装。
3. 有了人数通道 + 文本表述器，整条链路就能第一次跑**真实数据**（行为标签留空并标注）。
