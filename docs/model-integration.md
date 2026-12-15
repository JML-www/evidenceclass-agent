# 换基底模型操作手册

> 目标：**换模型不改代码**。下面三条路都走界面或一个配置文件，不需要动 Python。

## 一、三种接入方式

| 方式 | 适用 | 怎么配 | 数据是否出境 |
|---|---|---|---|
| **A. 平台内置（智谱免费档）** | 只想先跑通 | 设置 → 模型能力，直接选 | 是（走 `.env.local` 的 `GLM_API_KEY`） |
| **B. 自建 OpenAI 兼容端点** | **接你自己的模型（推荐）** | 设置 → 模型能力 → 自建端点，填表保存 | 地址是 `127.0.0.1` / `localhost` 时**不算**出境；其它主机按云端处理 |
| **C. 本地 Qwen 权重** | 完全离线 | `.env.local` 填 `LOCAL_QWEN_MODEL_PATH` | 否（进程内推理） |

B 是这一版新增的，也是你后续主要用的那条。

## 二、走 B：接自己的模型（5 步）

1. 起你的服务，确认它是 **OpenAI 兼容**的，即 `POST {base_url}/chat/completions` 可用。
   - Ollama：`ollama serve`，`base_url = http://127.0.0.1:11434/v1`
   - vLLM：`vllm serve <model>`，`base_url = http://127.0.0.1:8000/v1`
   - LM Studio / 自建网关同理
2. 打开 **设置 → 模型能力 → 自建端点**，填：

   | 字段 | 说明 |
   |---|---|
   | 名称 | 只用于界面识别，例：`本机 vLLM` |
   | 地址 | 必须 `http(s)://`。**带 `/v1`** |
   | API Key | 本机部署通常留空；留空时会自动填一个占位值（OpenAI SDK 不接受空 Key） |
   | 文本模型名 | 例如 `qwen2.5-7b-instruct`。不需要文本能力可留空 |
   | 视觉模型名 | 例如 `qwen2.5-vl-7b`。不需要视觉能力可留空 |

3. 点 **保存端点**。保存后它会以 `xxx（自建端点）` 出现在上面的两个下拉里。
4. 在 **文本模型 / 视觉模型** 下拉里选中它。选中后才真正生效——保存端点只是让它"可被选"。
5. **验证是否真的在用**：跑一次分析，打开任务页右侧「本次模型调用」，应当看到你的模型名、调用次数与耗时。

> 删不掉端点？说明它正被选为当前模型。先把下拉改回「默认」，再删。

## 三、怎么确认"换了模型真的生效了"

不要看设置页。看**任务页 → 本次模型调用**：

```
glm-4v-flash            1 次   平均 8.0 秒
视觉 · zhipu-glm        成本：免费
```

- 显示的是**这次运行实际调用过**的 Provider 与模型名，来自 `model_calls` 表；
- 没有记录时会显示「本次运行没有留下调用记录」——这也是实话，不是「调用了 0 次」；
- 每条证据的 `model_revision` 也写了实际模型名，可用于事后按模型分组统计。

## 四、对新模型的硬要求

不是所有"能聊天的模型"都能当观测者。视觉链路要求：

| 要求 | 说明 | 不满足会怎样 |
|---|---|---|
| OpenAI 兼容 `chat/completions` | 视觉走 `image_url` + base64 data URI | 直接连不上 / 400 |
| 能读图 | 不是纯文本模型 | 返回空或报错 |
| **能稳定输出 JSON** | 观测请求带 `response_format=json_schema`；模型至少要能按 schema 输出 | `SchemaParseError`，该帧记失败 |
| 六类标签**各出现一次** | 契约要求 `min_length=max_length=6`；缺项即整帧不合规 | 同一帧重试一次后判失败 |

文本链路（报告问答）要求低得多：能按 JSON 输出即可。

**实测记录**（`docs/planning/09`）：`glm-4v-flash` 在给足英文样例后能过契约，但计数常为 null；本地 Qwen3.5-0.8B 契约 2/2 通过但计数多为 null。也就是说——**能验证链路 ≠ 能产出数据**。拿模型产论文数据前，先用一段真实素材看 `evidence` 里有没有像样的数字。

## 五、常见失败与对应动作

| 现象 | 原因 | 怎么改 |
|---|---|---|
| 保存端点后下拉里没有 | 两个模型名都留空了 | 至少填一个 |
| 选中后跑任务报「读不到端点地址」 | 端点被删了或不属于当前工作区 | 重新保存端点并重新选 |
| 报「自建端点没有为 vision 配置模型名」 | 只填了文本模型名，却把它选作视觉模型 | 补视觉模型名，或改选别的视觉模型 |
| 每次调用都 `SchemaParseError` | 模型不支持 `json_schema`，或不肯输出完整 JSON | 换模型；或先用文本链路验证连通性 |
| 任务成功但证据数为 0 | 模型返回了空观察 | 看 `model_calls` 里的失败次数与 `runs/raw-responses/` 的原始返回 |
| 本机端点被出境策略拦住 | base_url 填了局域网 IP（如 `192.168.x.x`） | 只有 `127.0.0.1` / `localhost` / `::1` 算本机；其它地址要在设置里放宽出境策略 |
| 改了地址但行为没变 | 适配器缓存 | 保存端点会清缓存；改 `.env.local` 则需重启服务 |

## 六、成本口径

- 内置免费模型：`cost_known=true, cost=0` → 界面显示「免费」；
- 自建端点：平台不掌握你的单价 → `cost=null` → 界面显示「未知」；
- **不要**因为它显示「未知」就以为记账坏了：未知是如实的结果，不是缺省值。

## 七、代码位置（万一要改）

| 事 | 文件 |
|---|---|
| 目录（哪些模型可选） | `packages/model_gateway/catalog.py` 的 `CATALOG` |
| 自建端点条目合成 | 同文件 `custom_specs()` |
| 端点读写 | `packages/persistence/model_endpoints.py` |
| 适配器装配 | `apps/worker/runtime_bootstrap.py` 的 `_build_adapter()` |
| 调用记账 | `packages/observability/model_ledger.py` |
| 界面 | `apps/web/src/features/settings/SettingsPage.tsx`（端点表单）、`features/run/RunPage.tsx`（调用台账） |

改动后的验收：`pytest tests/unit/api/test_model_endpoints.py tests/unit/observability/test_model_ledger.py` + `scripts/verify-system.py --with-tests`。
