# 威胁模型（阶段 13.4）

本文件记录 EvidenceClass Agent 的资产、攻击面与缓解措施，并标注**具体实现位置**，
便于逐条核对。每条同时写明「已缓解」与「残留风险」，不把待办写成已完成。

## 0. 范围与部署假设

- 单机部署：API（:8000，同时托管前端）+ Celery Worker + PostgreSQL + Redis + MinIO。
- 默认使用**本地模型**；外部模型必须显式开启（见第 5 节）。
- 使用者是教师/教研员；数据为课堂影像，**包含未成年人影像**，按敏感个人信息处理。

---

## 1. 跨租户访问

| | |
|---|---|
| **资产** | 其他工作区的任务、媒体、观察、证据、报告、会话记录 |
| **攻击者** | 已注册的合法用户（持有自己的 token） |
| **入口** | `X-Workspace-ID` 请求头；按 id 直接访问资源；预签名 URL |

**缓解**

- 每个请求先过 `_workspace_id()`：请求的工作区必须是该用户在 `workspace_members`
  里的成员，或是 `workspaces.owner_id` 指向的 owner，否则 403。
- 所有数据访问按 `workspace_id` 过滤，例如 `get_job(session, job_id, workspace_id)`；
  换一个工作区就查不到同一条记录。
- 阶段 13.1 新增资源级 RBAC：`require_permission()` 在成员校验之上再校验角色，
  12 个写端点已全部接入。
- 签名 URL 由 `artifact_download_url(workspace_id=...)` / `download_url(...)`
  生成，SQL 条件包含 workspace，跨租户取不到 URL。

**验证**

- `tests/unit/api/test_stage13_rbac.py`：A/B 两个工作区的越权矩阵（25 条）。
- `tests/unit/object_storage/test_object_storage.py`：用另一个工作区取下载 URL
  抛 `StorageResourceNotFound`。

**残留风险**：工作区切换依赖前端传 `X-Workspace-ID`；后端已做成员校验，
但一旦引入「工作区共享/邀请审批」，需要重新评估邀请链路的信任边界。

---

## 2. 恶意媒体

| | |
|---|---|
| **资产** | Worker 主机、下游模型进程、磁盘与对象存储 |
| **攻击者** | 任何能上传素材的用户；被伪造的媒体文件 |
| **入口** | 上传接口、媒体解码（FFmpeg）、探测（ffprobe） |

**缓解**

- MIME 白名单（`packages/object_storage/service.py` 的 `ALLOWED_MIME_TYPES`），
  不在白名单的类型连上传票据都开不出来。
- **按内容校验**而非扩展名：`_looks_like()` 检查 magic bytes
  （PNG 头、JPEG SOI/EOI、MP4 `ftyp`、WAV `RIFF/WAVE`、JSON 可解析、文本可 UTF-8 解码）。
- 大小三重核对：`stat.size` == 实际字节数 == 客户端上报值，且不超过票据上限。
- SHA-256 校验：字节被替换即拒绝。
- 上传票据 15 分钟过期；完成后临时对象删除，失败时回滚已复制的正式对象。
- 解码参数上限（`packages/media_pipeline/probe.py` 的 `ProbePolicy`）：
  时长 ≤ 600s、文件 ≤ 512MB、分辨率 ≤ 3840×2160、fps ≤ 120、流数 ≤ 16、
  元数据 ≤ 64KB、codec 白名单、`validate_decode=True`、工具超时 120s。

**验证**

- `tests/unit/security/test_stage13_file_safety.py`：伪文件（PNG/JPEG 互相冒充、
  可执行文件冒充 PNG）、超大文件、哈希不符、票据过期、越权开票。

**残留风险**：magic bytes 只保证「文件头像」，不保证解码器安全；
FFmpeg 自身的解析漏洞仍存在，只能靠版本更新与超时限制收敛影响面。

---

## 3. Prompt Injection

| | |
|---|---|
| **资产** | Agent 的判断与后续动作 |
| **攻击者** | 在课堂影像里放置文字的人（板书、纸张、音频） |
| **入口** | 模型上下文中的媒体内容 |

**缓解**

- 模型输出经 **JSON Schema 校验**（`observe_structured`），不是自由文本；
  解析失败的输出不会进入下游。
- Agent 的下一步由**状态机**驱动（`packages/agent_runtime/state_machines.py`），
  而不是让模型自由决定调用哪个工具——模型无法通过一段文字改变流程。
- 工具调用受注册表白名单约束（`packages/agent_runtime/tools.py` 的 `allowed_tools`），
  不在白名单的工具名直接 `TOOL_REGISTRY_REJECTED`。
- 报告问答的提示词显式限定「只能依据【可用证据】回答，不得引入外部知识」。

**验证**

- `tests/unit/agent_runtime/`：状态机与注册表拒绝非法工具名。

**残留风险（已实测）**：本地 0.8B 模型会产生**幻觉**——用纯蓝色测试图提问
「画面里有没有学生」时会回答「有学生」。这属于模型能力问题而非注入，
但同样会污染结论。**建议**：换更大模型，或增加「回答必须能被证据字面支持」
的后置校验。当前未实现该校验，属已知限制。

---

## 4. Tool 参数注入

| | |
|---|---|
| **资产** | 宿主机文件系统与进程 |
| **攻击者** | 通过文件名、媒体元数据影响命令行拼装的人 |
| **入口** | 传给 FFmpeg/ffprobe 的参数 |

**缓解**

- **不经过 shell**：`SubprocessCommandRunner.run()` 用参数向量 + `shell=False`
  （`packages/media_pipeline/tools.py`，注释明确 "media paths never pass through a shell"）。
- 文件名不参与服务端路径：对象键由服务端用 uuid 生成
  （`temporary/{workspace}/{job}/uploads/{uuid4()}`），用户提供的文件名从不进入 key。
- 存储层新增 `validate_object_key()` 纵深防御：拒绝 `..`、绝对路径、空段，
  即使将来有人把用户输入接进 key 也会在写入时立刻报错。
- 错误信息经 `sanitized_stderr()` 处理后才会进入日志与响应。

**验证**

- `tests/unit/security/test_stage13_file_safety.py`：9 种穿越形态被拒；
  直接调用存储后端的写入路径同样被拒。

---

## 5. 模型数据外发

| | |
|---|---|
| **资产** | 课堂影像与文本，可能含未成年人影像 |
| **攻击者** | 无（风险来自误配置与供应链） |
| **入口** | 任何指向外部 Provider 的模型调用 |

**已落地。**

- **两道防线，同一条判断依据**：调用点先按**生效策略**判断——
  `RuntimeWorker._assert_egress_allowed()` 管视觉链路、`_model_answer()` 管报告问答；
  适配器内部再用**同一个生效值**兜底（`openai_compatible.py` / `funasr_http.py`
  在真正发请求处调用）。调用方通过 ContextVar 把生效值带进适配器，两层不会各按各的算。
- 生效策略按**三层**取第一个有值的：工作区显式配置（`workspace_policies`，
  NULL = 未设置）> 部署默认（环境变量 `EVIDENCECLASS_EGRESS_POLICY`）> 代码兜底
  `local_only`。取的是第一层，不是最严格的一层。
- 未识别的 Provider 一律按外部处理（`is_external_provider()` fail closed）；
  工作区未设置且部署默认也没设时读出来是 `local_only`；任一层的值写错同样回退 `local_only`。
- 本地模型（`local-qwen-temporary`、`fake`）不出境，不产生额外查询开销。

> 已修的缺陷（2026-09-30）：这一列原本 `NOT NULL DEFAULT 'local_only'`，使
> 「用户选了最严格档」与「只是抄了默认值」在数据里不可区分，部署级环境变量因此
> 永远被盖住、成了死配置（表现为服务端已放开却仍然 `EGRESS_DENIED`）。
> 现在该列可空，NULL 明确表示「未设置」。老库中那批 `local_only` 行由启动期
> 一次性复位为 NULL，且用 `schema_migrations` 标记保证只复位一次——
> 否则每次重启都会抹掉用户在新语义下真的选的「仅本地」。

**验证**

- `tests/unit/security/test_stage13_egress.py`：策略解析规则 + 两个适配器被真实拦截。
- `tests/unit/security/test_stage13_egress_workspace.py`：**工作区策略确实生效**——
  改配置前后行为相反。这条专门防止"策略存下来却没人读"的回归（早期实现正是如此）。

---

## 6. 预签名 URL 泄漏

| | |
|---|---|
| **资产** | 媒体文件与报告产物 |
| **攻击者** | 拿到 URL 的第三方（日志、截图、转发） |
| **入口** | 上传/下载 URL |

**缓解**

- 上传票据有效期 15 分钟（`issue_upload`），下载 URL 默认 10 分钟
  （`artifact_download_url` 的 `expires=timedelta(minutes=10)`）。
- URL 只能访问**单个对象键**，且对象键不含原始文件名。
- 生成 URL 前先做 workspace 归属校验，越权直接抛错而不是返回 URL。
- 记录请求日志时用 `[redacted-data-ref]` / `[redacted-media-ref]` 替换 URL 与路径。

**残留风险**：URL 在有效期内可被转发复用。若需要更强约束，可改为一次性下载代理
（API 中转 + 权限复检），代价是吞吐下降。

---

## 7. 日志泄漏

| | |
|---|---|
| **资产** | 证据文本、联系方式、媒体路径 |
| **攻击者** | 能读到日志的人 |
| **入口** | 应用日志、模型调用记录、错误详情 |

**缓解**

- 脱敏函数（`apps/api/main.py`）对以下模式做替换后再写日志：
  `data:` URI → `[redacted-data-ref]`；绝对路径/盘符路径 → `[redacted-media-ref]`；
  邮箱与手机号 → `[redacted-contact]`。
- 媒体工具的错误详情经 `sanitized_stderr()` 收敛，不直接回传原始 stderr。
- **日志不记录原始媒体内容**，只记录对象键与元数据。

---

## 8. 生成 HTML 注入

| | |
|---|---|
| **资产** | 查看报告的浏览器会话 |
| **攻击者** | 能把文字写进证据/建议的人（含模型输出的观察文本） |
| **入口** | 报告 HTML 渲染 |

**缓解**

- `render_html()` 对**每个**用户可控字段调用 `html.escape()`：
  指标名与值、证据 id/来源/事实、行动建议与复测说明、任务 id、分析模式。
- 报告是自包含静态 HTML，不加载外部脚本与样式。

**验证**

- `tests/unit/security/test_stage13_file_safety.py`：
  `<script>` 载荷与属性闭合载荷均被转义。

---

## 9. 供应链依赖

| | |
|---|---|
| **资产** | 构建与运行环境 |
| **攻击者** | 被投毒的上游包 |
| **入口** | pip 依赖解析 |

**现状与待办**

- 已有：`pyproject.toml` 声明依赖；CI 用 `pip install -e ".[dev]"`。
- **缺口**：仓库内没有 lock 文件，依赖版本未完全固定。计划在阶段 14.3
  引入锁文件并在 CI 增加 `pip-audit` 与秘密扫描。
- CI 已具备 `contents: read` 最小权限；尚无 SBOM 产出。

---

## 10. 未成年人数据长期保留

| | |
|---|---|
| **资产** | 课堂影像、观察记录、报告 |
| **攻击者** | 无（风险是"留太久"本身） |
| **入口** | 默认保留策略 |

**已落地。** 默认值如下（可按工作区配置）：

| 数据 | 默认保留 | 删除策略 |
|---|---:|---|
| 原始媒体 | 7 天 | 用户可立即删除；后台清理对象 |
| 抽帧/音频临时文件 | 24 小时 | Run 结束后立即清理 |
| 结构化观察 | 30 天或按配置 | 随 Job 一并删除 |
| 产物（报告等） | 30 天或按配置 | 保留审计记录后删除对象 |
| 系统日志 | 14–30 天 | 不含原始媒体 |
| 评测数据 | 单独授权 | 不自动取自生产数据 |

**验证**

- `tests/unit/security/test_stage13_retention.py`：删除后数据库标记与保留期计算、
  保留期未到不清理、到期后对象存储与业务记录被清除、**删除审计仍然留存**、清理幂等。
- 删除入口 `DELETE /api/v1/jobs/{job_id}` 需要 `job:delete`（仅 Owner）；
  重复删除返回 409（明确告知"已删除"），而不是静默成功。
- 向量索引当前不持有任务级数据（RAG 按工作区组织），缓存层也没有任务级缓存；
  两者已列入 `job_deletion_surfaces()` 清单，将来引入时会随之覆盖，不会漏掉。

---

## 维护约定

- 新增外部输入入口（上传类型、Webhook、导入格式）时，必须回到本文件对应章节补充。
- 每条「残留风险」在修掉之前保持可见；解决后在对应条目下更新为「已缓解」并附验证路径。
