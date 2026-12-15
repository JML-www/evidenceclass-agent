import { mockAnswerCitations, mockArtifacts, mockEvidence, mockJobs, mockReviewItems, mockSteps } from './mock'
import type { AgentStep, Answer, Citation, ConversationMessage, Evidence, Job, JobFailure, ReviewItem } from '../types'
import type { CreateJobRequest, JobResponse } from './openapi.generated'

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? '/api/v1'
// Mock 数据层只在开发态启用。这里刻意写成纯字面量表达式：生产构建下结果为
// 常量 false，打包器据此把整条 Mock 分支连同演示数据一起剔除，交付包里不会
// 残留演示任务名之类的字符串。开发态可用 VITE_USE_MOCK_API=false 关掉。
const USE_MOCK = import.meta.env.DEV && import.meta.env.VITE_USE_MOCK_API !== 'false'
const mockConversationMessages = new Map<string, ConversationMessage[]>()
const mockConversations = new Map<string, Conversation>()

export const isMockApi = USE_MOCK

function authHeaders(init?: RequestInit): Headers {
  const headers = new Headers(init?.headers)
  if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  const token = window.localStorage.getItem('evidenceclass.access_token')
  const workspace = window.localStorage.getItem('evidenceclass.workspace_id')
  if (token) headers.set('Authorization', `Bearer ${token}`)
  if (workspace) headers.set('X-Workspace-ID', workspace)
  return headers
}

/** 令牌失效时广播，外壳据此把用户送回登录页。 */
export const UNAUTHORIZED_EVENT = 'evidenceclass:unauthorized'

/**
 * 判断产物地址是不是后端自己的接口。
 *
 * 本地零依赖模式下没有对象存储服务，后端把上传/下载地址换成同源的 /api/v1 端点，
 * 这类地址必须带鉴权头；MinIO 预签名地址与 data: 地址自带授权信息，绝不能加头，
 * 否则会破坏签名校验。
 */
function isSameOriginUrl(url: string): boolean {
  return url.startsWith('/') || url.startsWith(window.location.origin)
}

async function rawRequest(path: string, init?: RequestInit): Promise<Response> {
  const response = await fetch(`${API_BASE}${path}`, { ...init, headers: authHeaders(init) })
  // 401 说明本地令牌已经对不上后端（换过密钥、换过库、或工作区被删）。
  // 这里统一清掉会话并存并广播一次：否则每个按钮都只会静默失败，
  // 用户看到的就是"点了没反应"。
  if (response.status === 401) {
    window.localStorage.removeItem('evidenceclass.access_token')
    window.localStorage.removeItem('evidenceclass.workspace_id')
    window.dispatchEvent(new CustomEvent(UNAUTHORIZED_EVENT))
  }
  return response
}

/**
 * 同一时刻对同一个 URL 的重复 GET 合并成一次真实请求。
 *
 * 任务进行中时，一段代码会同时触发多个视图的刷新（轮询、SSE 事件、动作后
 * 的 invalidate），它们请求的其实是同一份数据。合并后服务端每轮只看到一个
 * 请求，日志也就能真实反映「谁在取数」；写请求一律不合并。
 */
const inflightReads = new Map<string, Promise<unknown>>()

function dedupeRead<T>(key: string, run: () => Promise<T>): Promise<T> {
  const existing = inflightReads.get(key) as Promise<T> | undefined
  if (existing) return existing
  const pending = run().finally(() => {
    // 只有仍指向自己时才删除：否则并发中的新请求会被后完成的旧请求清掉。
    if (inflightReads.get(key) === pending) inflightReads.delete(key)
  })
  inflightReads.set(key, pending)
  return pending
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const method = (init?.method ?? 'GET').toUpperCase()
  const send = () => rawRequest(path, init)
  // 只对读接口去重。按路径 + 工作区分桶：换了工作空间必须各取各的。
  const response =
    method === 'GET'
      ? await dedupeRead(
          `${window.localStorage.getItem('evidenceclass.workspace_id') ?? ''}::${path}`,
          send,
        )
      : await send()
  if (!response.ok) {
    if (response.status === 401) throw new Error('登录状态已失效，请重新登录')
    throw new Error(await failureMessage(response))
  }
  // 204 没有响应体，直接 response.json() 会抛错；删除类接口返回的就是 204。
  if (response.status === 204) return {} as T
  return response.json() as Promise<T>
}

/**
 * 从失败响应里取出**人能读的那句话**。
 *
 * 原先这里只抛「请求失败（409）」。后端其实写好了原因（例如「该端点正被选为
 * 当前模型，请先改选别的模型」），但前端把它丢了——用户看到状态码只能猜，
 * 而这恰恰是「配置类操作」最容易卡住的地方。
 */
async function failureMessage(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as Record<string, unknown>
    const message = body.message ?? body.detail
    if (typeof message === 'string' && message.trim()) return message
    if (Array.isArray(message)) {
      // FastAPI 的校验错误：{detail: [{loc: [...], msg: "..."}]}。
      // 把 JSON 原样甩给用户等于没解释。
      const first = message[0] as Record<string, unknown> | undefined
      const loc = Array.isArray(first?.loc) ? first.loc.slice(1).join('.') : ''
      const text = String(first?.msg ?? '').trim()
      if (text) return loc ? `${loc}：${text}` : text
    }
  } catch {
    // 响应体不是 JSON（网关返回的 HTML 错误页等），退回状态码。
  }
  return `请求失败（${response.status}）`
}

/** 把接口返回的失败字段整理成结构化对象；老记录只有 error_code 时按码反查。 */
function toFailure(raw: Record<string, unknown>): JobFailure | undefined {
  const code = raw.error_code ? String(raw.error_code) : undefined
  if (!code) return undefined
  const action = raw.error_action ? (String(raw.error_action) as JobFailure['action']) : undefined
  return {
    code,
    category: raw.error_category ? String(raw.error_category) : undefined,
    retryable: typeof raw.error_retryable === 'boolean' ? raw.error_retryable : undefined,
    action,
    hint: raw.error_hint ? String(raw.error_hint) : undefined,
    stage: raw.failed_stage ? String(raw.failed_stage) : undefined,
    message: raw.error_message ? String(raw.error_message) : undefined,
  }
}

export async function listJobs(): Promise<Job[]> {
  if (USE_MOCK) return new Promise(resolve => setTimeout(() => resolve(mockJobs), 240))
  const jobs = await request<JobResponse[]>('/jobs')
  return jobs.map(job => ({
    id: String(job.job_id),
    title: String((job as JobResponse & { title?: unknown }).title ?? `分析任务 · ${String(job.job_id).slice(0, 8)}`),
    mode: String(job.mode ?? 'video').toUpperCase() as Job['mode'],
    status: String(job.status ?? 'QUEUED').toUpperCase() as Job['status'],
    progress: Number(job.progress ?? 0),
    // 保留后端原始时间戳。这里曾经先格式化成「11/13 11:50」，而侧栏又拿它去
    // `Date.parse` 算相对时间——「11/13 11:50」会被 V8 当成 2001 年，于是侧栏
    // 所有任务都显示成 2001/11/13。格式化必须发生在渲染处，不能进数据层。
    createdAt: String(job.created_at ?? ''),
    error: job.error_code ? String(job.error_code) : undefined,
    failure: toFailure(job as unknown as Record<string, unknown>),
    attempt: Number((job as unknown as Record<string, unknown>).attempt ?? 1),
    evidenceCount: Number((job as unknown as Record<string, unknown>).evidence_count ?? 0),
  }))
}

export async function getRun(jobId: string): Promise<{ job: Job; steps: AgentStep[] }> {
  if (USE_MOCK) return new Promise(resolve => setTimeout(() => resolve({ job: mockJobs.find(item => item.id === jobId) ?? mockJobs[0], steps: mockSteps }), 180))
  const rawJob = await request<Record<string, unknown>>(`/jobs/${jobId}`)
  const runs = await request<Array<Record<string, unknown>>>(`/jobs/${jobId}/agent-runs`)
  const runId = runs.at(-1)?.run_id
  const rawSteps = runId ? await request<Array<Record<string, unknown>>>(`/agent-runs/${runId}/steps`) : []
  const job: Job = {
    id: String(rawJob.job_id),
    title: String(rawJob.title ?? `分析任务 · ${jobId.slice(0, 8)}`),
    mode: String(rawJob.mode ?? 'video').toUpperCase() as Job['mode'],
    status: String(rawJob.status ?? 'QUEUED').toUpperCase() as Job['status'],
    progress: Number(rawJob.progress ?? 0),
    createdAt: String(rawJob.created_at ?? ''),
    error: rawJob.error_code ? String(rawJob.error_code) : undefined,
    failure: toFailure(rawJob),
    attempt: Number(rawJob.attempt ?? 1),
    evidenceCount: 0,
  }
  const steps: AgentStep[] = rawSteps.map((step, index) => {
    const node = String(step.node ?? `step_${index + 1}`)
    return {
      id: String(step.step_id ?? index),
      name: node,
      // 中文标签由后端随步骤一起下发（与 worker 的事件文案同源）。
      // 从前这里把节点名同时写进 label 与 name，界面上就是
      // 「inspect_assets inspect_assets」——两遍英文，一遍中文都没有。
      label: String(step.label ?? node),
      role: (step.role ? String(step.role) : undefined) as AgentStep['role'],
      roleLabel: step.role_label ? String(step.role_label) : undefined,
      status: normalizeStepStatus(step.status),
      summary: '',
      outputHash: step.output_hash ? String(step.output_hash) : undefined,
      createdAt: step.created_at ? String(step.created_at) : undefined,
      duration: undefined,
      retryCount: 0,
    }
  })
  return { job, steps }
}

function normalizeStepStatus(value: unknown): AgentStep['status'] {
  const status = String(value ?? '').toUpperCase()
  if (status.includes('SUCC') || status.includes('COMPLETE')) return 'completed'
  if (status.includes('FAIL')) return 'failed'
  if (status.includes('RUN')) return 'running'
  return 'pending'
}

/** 证据来源类型 → 界面标签。 */
const SOURCE_TYPE_LABELS: Record<string, string> = {
  observation: '视觉观察',
  asr_transcript: '语音转写',
  ocr_text: '画面文字',
  deterministic: '确定性指标',
  retrieval: '知识检索',
  explanation: '解释',
  // 视觉证据的 source_type 直接取分析模式（video / image / structured），
  // 不映射的话徽章上会显示成一个英文单词。
  video: '画面观察',
  image: '画面观察',
  structured: '结构化输入',
  speech: '语音转写',
}

/**
 * 把源素材取成可直接喂给 ``<video>`` / ``<img>`` 的 blob 地址。
 *
 * 与帧端点同理：素材内容端点在本地模式下需要 Authorization 头，而 ``<video>``
 * 标签自己不会带，所以必须先带鉴权取回字节再转 blob。调用方用完负责
 * ``URL.revokeObjectURL``。
 */
export async function fetchAssetBlobUrl(
  jobId: string,
  assetId: string,
): Promise<string | null> {
  if (USE_MOCK) return null
  try {
    const blob = await fetchArtifactBlob(`/api/v1/jobs/${jobId}/assets/${assetId}/content`)
    return URL.createObjectURL(blob)
  } catch {
    return null
  }
}

/**
 * 秒 → ``mm:ss``。
 *
 * 证据的时间轴标签必须是「时钟读数」而不是「15.0s」：用户要拿它对进度条，
 * 论文里引用也要能直接写成 00:15。
 */
export function formatClock(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return ''
  const total = Math.round(seconds)
  const minutes = Math.floor(total / 60)
  const rest = total % 60
  return `${String(minutes).padStart(2, '0')}:${String(rest).padStart(2, '0')}`
}

export async function listEvidence(jobId: string): Promise<Evidence[]> {
  if (USE_MOCK) return new Promise(resolve => setTimeout(() => resolve(mockEvidence), 180))
  const items = await request<Array<Record<string, unknown>>>(`/jobs/${jobId}/evidence`)
  return items.map((item, index) => {
    const limitations = Array.isArray(item.limitations) ? item.limitations.map(String) : []
    const sourceType = String(item.source_type ?? 'observation')
    // 保留原始秒数：界面据此回调 /jobs/{id}/frames 取当时的画面，并把播放器
    // 定位到这一刻。没有它就是「整段素材的全局观察」，不该伪装成某个时刻。
    const startSec =
      typeof item.timestamp_start_sec === 'number' ? item.timestamp_start_sec : null
    const endSec = typeof item.timestamp_end_sec === 'number' ? item.timestamp_end_sec : null
    return {
      id: String(item.evidence_id ?? `EV-${index + 1}`),
      time: formatClock(startSec) || (endSec != null ? formatClock(endSec) : ''),
      timestampSec: startSec,
      timeEndSec: endSec,
      sourceType,
      source: SOURCE_TYPE_LABELS[sourceType] ?? sourceType,
      // source_ref 是「证据来自哪一帧/哪一段」的内部编号，界面上作为定位信息
      // 展示（帧 1、片段 3），不再当作「来源」——那样只会显示一个光秃秃的数字。
      frameRef: String(item.source_ref ?? ''),
      tag: SOURCE_TYPE_LABELS[sourceType] ?? sourceType,
      region: '',
      review: '未知' as const,
      observation: String(item.fact ?? '未提供原始观察'),
      deterministic: '',
      limitations,
      explanation: '',
      // 模型没给置信度就是 null（未提供）。把它写成 0 会在界面上显示
      // 「置信度 0%」——那是替模型编了一个它从未表达过的判断。
      confidence: typeof item.confidence === 'number' ? item.confidence : null,
    }
  })
}

/**
 * 取任务源素材在某一时刻的画面，返回可直接给 `<img>` 用的 blob URL。
 *
 * 用 fetch + blob 而不是直接写 `<img src>`：帧端点需要 Authorization 头，
 * 而 `<img>` 标签无法携带它。调用方用完应当 URL.revokeObjectURL 释放。
 */
export async function fetchJobFrame(
  jobId: string,
  atSeconds: number,
): Promise<string | null> {
  if (USE_MOCK) return null
  const response = await rawRequest(`/jobs/${jobId}/frames?at=${atSeconds.toFixed(3)}`)
  if (!response.ok) return null
  const blob = await response.blob()
  return URL.createObjectURL(blob)
}

/** 一次任务里真实发生过的模型调用（按 Provider + 模型 + 能力分组）。 */
export type JobModelCallEntry = {
  provider: string
  model: string
  capability: string
  calls: number
  failed: number
  avgLatencyMs: number | null
  maxLatencyMs: number | null
  inputTokens: number
  outputTokens: number
  cost: number | null
  costKnownCalls: number
}

export type JobModelCalls = {
  jobId: string
  entries: JobModelCallEntry[]
  totalCalls: number
  failedCalls: number
  cost: number | null
  costKnownCalls: number
  /** false 表示「没有留下记录」，与「调用了 0 次」是两件事。 */
  recorded: boolean
}

/**
 * 取本次任务的模型调用台账。
 *
 * 这是判断「换了基底模型有没有真的生效」的唯一凭据：设置页里的选择只说明
 * 配置，这里记录的是实际调用过的 Provider 与模型名。
 */
export async function getJobModelCalls(jobId: string): Promise<JobModelCalls> {
  if (USE_MOCK) {
    return {
      jobId,
      entries: [],
      totalCalls: 0,
      failedCalls: 0,
      cost: null,
      costKnownCalls: 0,
      recorded: false,
    }
  }
  const raw = await request<Record<string, unknown>>(`/jobs/${jobId}/model-calls`)
  const entries = Array.isArray(raw.entries)
    ? (raw.entries as Array<Record<string, unknown>>).map(item => ({
        provider: String(item.provider ?? 'unknown'),
        model: String(item.model ?? 'unknown'),
        capability: String(item.capability ?? 'text'),
        calls: Number(item.calls ?? 0),
        failed: Number(item.failed ?? 0),
        avgLatencyMs:
          typeof item.avg_latency_ms === 'number' ? item.avg_latency_ms : null,
        maxLatencyMs:
          typeof item.max_latency_ms === 'number' ? item.max_latency_ms : null,
        inputTokens: Number(item.input_tokens ?? 0),
        outputTokens: Number(item.output_tokens ?? 0),
        cost: typeof item.cost === 'number' ? item.cost : null,
        costKnownCalls: Number(item.cost_known_calls ?? 0),
      }))
    : []
  return {
    jobId: String(raw.job_id ?? jobId),
    entries,
    totalCalls: Number(raw.total_calls ?? 0),
    failedCalls: Number(raw.failed_calls ?? 0),
    cost: typeof raw.cost === 'number' ? raw.cost : null,
    costKnownCalls: Number(raw.cost_known_calls ?? 0),
    recorded: Boolean(raw.recorded),
  }
}

export async function listAssets(jobId: string): Promise<Array<Record<string, unknown>>> {
  if (USE_MOCK) return []
  return request<Array<Record<string, unknown>>>(`/jobs/${jobId}/assets`)
}

export async function initUpload(jobId: string, expectedMime: string, maxSizeBytes: number, role = 'source'): Promise<Record<string, unknown>> {
  if (USE_MOCK) return { upload_id: `upload_${Date.now()}`, upload_url: '', expected_mime: expectedMime, max_size_bytes: maxSizeBytes }
  return request<Record<string, unknown>>(`/jobs/${jobId}/assets/uploads`, { method: 'POST', body: JSON.stringify({ expected_mime: expectedMime, max_size_bytes: maxSizeBytes, role }) })
}

export async function completeUpload(jobId: string, uploadId: string, expectedSizeBytes: number, expectedSha256: string): Promise<Record<string, unknown>> {
  if (USE_MOCK) return { asset_id: `asset_${Date.now()}`, size_bytes: expectedSizeBytes, sha256: expectedSha256 }
  return request<Record<string, unknown>>(`/jobs/${jobId}/assets/uploads/${uploadId}/complete`, { method: 'POST', body: JSON.stringify({ expected_size_bytes: expectedSizeBytes, expected_sha256: expectedSha256 }) })
}

export async function uploadToSignedUrl(url: string, file: File, onProgress?: (progress: number) => void): Promise<void> {
  if (!url) return
  // memory:// 之类不是浏览器能访问的协议：出现它说明后端把上传地址当成对象存储地址，
  // 也就是本地模式的替换逻辑没生效（多半是后端还跑着旧版本）。这里明确报错，
  // 否则浏览器只给一个 CORS 报错，界面上看起来就是「点了没反应」。
  if (!url.startsWith('/') && !/^https?:/i.test(url)) {
    throw new Error(
      `上传地址不可用（${url.split(':')[0]}://）：后端可能仍是旧版本，请重启后端服务后重试。`,
    )
  }
  const sameOrigin = isSameOriginUrl(url)
  const token = sameOrigin ? window.localStorage.getItem('evidenceclass.access_token') : null
  const workspace = sameOrigin ? window.localStorage.getItem('evidenceclass.workspace_id') : null
  await new Promise<void>((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('PUT', url)
    xhr.setRequestHeader('Content-Type', file.type || 'application/octet-stream')
    if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`)
    if (workspace) xhr.setRequestHeader('X-Workspace-ID', workspace)
    xhr.upload.onprogress = event => { if (event.lengthComputable) onProgress?.(Math.round((event.loaded / event.total) * 100)) }
    xhr.onload = () => xhr.status >= 200 && xhr.status < 300 ? resolve() : reject(new Error(`上传失败（${xhr.status}）`))
    xhr.onerror = () => reject(new Error('上传连接失败'))
    xhr.send(file)
  })
}

export async function sha256Hex(file: File): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer())
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
}

/**
 * 取产物内容。
 *
 * 报告、分析结果、证据导出都走这里：同源地址带上鉴权头，外部预签名地址原样请求。
 * 直接用 window.open / <a href> 打开同源产物地址是行不通的——浏览器发起的跳转
 * 带不上 Authorization 头，后端会回 401，用户看到的就是「点了没反应」。
 */
export async function fetchArtifactBlob(url: string): Promise<Blob> {
  const response = isSameOriginUrl(url)
    ? await fetch(url, { headers: authHeaders() })
    : await fetch(url)
  if (!response.ok) throw new Error(`无法获取产物（${response.status}）`)
  return response.blob()
}

/** 把产物取成临时地址，供 <a download> 或新标签页打开使用。 */
export async function artifactObjectUrl(url: string): Promise<string> {
  return URL.createObjectURL(await fetchArtifactBlob(url))
}

export async function listArtifacts(jobId: string): Promise<Array<Record<string, unknown>>> {
  // Mock 模式只有一个演示任务，直接返回它的产物即可（不必按 id 判断，
  // 那种写法会把演示 id 带进生产产物）。
  if (USE_MOCK) return mockArtifacts
  return request<Array<Record<string, unknown>>>(`/jobs/${jobId}/artifacts`)
}

/** 产物清单里界面需要的最小字段集合。 */
export interface JobArtifact {
  artifact_id: string
  kind: string
  mime: string
  version: string
  size_bytes: number
  sha256: string
  download_url: string
}

/**
 * 列出任务的产物。
 *
 * 后端返回的字段名带下划线且可能缺项，这里统一成结构化类型：
 * 界面若直接读 `Record<string, unknown>`，少一个字段就是运行时 undefined，
 * 而 TypeScript 不会报错——产物按钮会静默失效。
 */
export async function listJobArtifacts(jobId: string): Promise<JobArtifact[]> {
  const raw = await listArtifacts(jobId)
  return raw
    .map(item => ({
      artifact_id: String(item.artifact_id ?? ''),
      kind: String(item.kind ?? ''),
      mime: String(item.mime ?? 'application/octet-stream'),
      version: String(item.version ?? ''),
      size_bytes: Number(item.size_bytes ?? 0),
      sha256: String(item.sha256 ?? ''),
      download_url: String(item.download_url ?? ''),
    }))
    .filter(item => item.artifact_id !== '' && item.download_url !== '')
}

/** 读一个 JSON 产物（analysis_result 走这里）。 */
export async function readArtifactJson<T = unknown>(url: string): Promise<T> {
  const blob = await fetchArtifactBlob(url)
  return JSON.parse(await blob.text()) as T
}

/**
 * 下载产物到本地。
 *
 * 必须走 blob：同源产物端点需要 Authorization 头，而 `<a href>` 的浏览器跳转
 * 带不上，用户看到的就是「点了没反应」。object URL 释放要延后——立即 revoke
 * 在部分浏览器会让下载拿到空文件。
 */
export async function downloadArtifact(url: string, filename: string): Promise<void> {
  const objectUrl = URL.createObjectURL(await fetchArtifactBlob(url))
  const anchor = document.createElement('a')
  anchor.href = objectUrl
  anchor.download = filename
  anchor.rel = 'noopener'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  setTimeout(() => URL.revokeObjectURL(objectUrl), 10_000)
}

/** 在新标签页预览产物（仪表盘 HTML、Markdown 报告）。 */
export async function openArtifactInTab(url: string): Promise<void> {
  const blob = await fetchArtifactBlob(url)
  const objectUrl = URL.createObjectURL(blob)
  window.open(objectUrl, '_blank', 'noopener')
  setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000)
}

export async function startJob(jobId: string): Promise<Record<string, unknown>> {
  if (USE_MOCK) {
    const job = mockJobs.find(item => item.id === jobId)
    if (job) { job.status = 'RUNNING'; job.progress = Math.max(job.progress, 5) }
    return { job_id: jobId, run_id: `run_${Date.now()}`, job_status: job?.status ?? 'RUNNING', run_status: 'INSPECTING' }
  }
  return request<Record<string, unknown>>(`/jobs/${jobId}/start`, { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() } })
}

/**
 * 删除任务（阶段 13.3）。
 *
 * 后端会先写删除审计，再把任务标记为待清理并计算保留期，到期后清理对象存储；
 * 需要 Owner 权限（`job:delete`）。
 */
export async function deleteJob(jobId: string): Promise<void> {
  if (USE_MOCK) return
  await request(`/jobs/${jobId}`, { method: 'DELETE' })
}

export async function cancelJob(jobId: string): Promise<Job | null> {
  if (USE_MOCK) {
    const job = mockJobs.find(item => item.id === jobId)
    if (job) { job.status = 'CANCELLED'; return job }
    return null
  }
  const raw = await request<Record<string, unknown>>(`/jobs/${jobId}/cancel`, { method: 'POST' })
  return { id: String(raw.job_id), title: String(raw.title ?? `分析任务 · ${String(raw.job_id).slice(0, 8)}`), mode: String(raw.mode ?? 'video').toUpperCase() as Job['mode'], status: String(raw.status ?? 'CANCELLED').toUpperCase() as Job['status'], progress: Number(raw.progress ?? 0), createdAt: String(raw.created_at ?? ''), error: raw.error_code ? String(raw.error_code) : undefined, evidenceCount: Number(raw.evidence_count ?? 0) }
}

export async function rerunJob(jobId: string): Promise<Record<string, unknown>> {
  if (USE_MOCK) {
    const source = mockJobs.find(item => item.id === jobId)
    const job: Job = { ...(source ?? mockJobs[0]), id: `job_${Math.random().toString(16).slice(2, 8)}`, status: 'RUNNING', progress: 5, createdAt: '刚刚' }
    mockJobs.unshift(job)
    return { job_id: job.id, run_id: `run_${Date.now()}`, job_status: job.status, run_status: 'INSPECTING' }
  }
  return request<Record<string, unknown>>(`/jobs/${jobId}/rerun`, { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() } })
}

export async function retryJob(jobId: string): Promise<Record<string, unknown>> {
  if (USE_MOCK) {
    const job = mockJobs.find(item => item.id === jobId)
    if (job) { job.status = 'RUNNING'; job.progress = Math.max(job.progress, 5); job.error = undefined }
    return { job_id: jobId, run_id: `run_${Date.now()}`, job_status: job?.status ?? 'RUNNING', run_status: 'INSPECTING' }
  }
  return request<Record<string, unknown>>(`/jobs/${jobId}/retry`, { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() } })
}

export type LoginResponse = { access_token: string; token_type: string; user_id: string; workspace_id?: string | null }

export async function login(email: string, password: string): Promise<LoginResponse> {
  if (USE_MOCK) return { access_token: 'mock-token', token_type: 'bearer', user_id: 'mock-user', workspace_id: 'workspace_mock' }
  return request<LoginResponse>('/auth/login', { method: 'POST', body: JSON.stringify({ email, password }) })
}

export async function register(email: string, password: string, workspaceName: string): Promise<LoginResponse> {
  if (USE_MOCK) return { access_token: 'mock-token', token_type: 'bearer', user_id: 'mock-user', workspace_id: 'workspace_mock' }
  return request<LoginResponse>('/auth/register', { method: 'POST', body: JSON.stringify({ email, password, workspace_name: workspaceName }) })
}

export type MeResponse = {
  user_id: string
  email: string | null
  workspace_id: string
  workspace_name: string | null
  role: string
}

export type WorkspaceSummary = {
  workspace_id: string
  name: string
  role: string
  is_current: boolean
}

export type PasswordResetAccepted = {
  status: string
  expires_in_seconds: number
  /** local = 本地模式直接回给界面；log = 只写服务端日志。 */
  delivery: 'local' | 'log'
  code?: string | null
}

export async function getMe(): Promise<MeResponse> {
  if (USE_MOCK) {
    return {
      user_id: 'mock-user',
      email: 'demo@example.test',
      workspace_id: 'workspace_mock',
      workspace_name: '演示工作区',
      role: 'OWNER',
    }
  }
  return request<MeResponse>('/me')
}

export type SystemInfo = {
  database: string
  database_label: string
  object_store: string
  object_store_label: string
  object_store_durable: boolean
  worker_mode: string
  worker_label: string
  worker_isolated: boolean
}

/**
 * 运行环境自述。
 *
 * 设置页不再自己猜「后端服务与 PostgreSQL」——本地零依赖模式跑的是 SQLite +
 * 文件目录，写死的结论只会让用户按错误的前提排查问题。
 */
export async function getSystemInfo(): Promise<SystemInfo | null> {
  if (USE_MOCK) return null
  try {
    return await request<SystemInfo>('/system/info')
  } catch {
    return null
  }
}

export type EvaluationDataset = {
  name: string
  path: string
  declared_records: number
  actual_records: number
  /** 清单声明的条数与文件实际行数是否一致。不一致说明清单过期或文件被改过。 */
  verified: boolean
  sha256_prefix: string
}

export type EvaluationSummary = {
  available: boolean
  reason?: string
  manifest?: {
    version: string | null
    created_at: string | null
    updated_at: string | null
    synthetic: boolean
    authorization_status: string | null
    private_assets: boolean
    splits: Record<string, number>
  }
  datasets: EvaluationDataset[]
  all_verified?: boolean
  runs_total: number
  runs: Array<{
    dataset_version: string
    system_version: string
    metrics: Record<string, unknown>
    created_at: string | null
  }>
}

/**
 * 评测数据集与运行记录。
 *
 * 评测页曾经把「52 / 40 / 50 条样本」写死在组件里，而清单文件写的是 142 / 40 / 50。
 * 现在数字一律来自这份接口：清单声明多少、文件实际多少、两者是否一致，一起显示。
 */
export async function getEvaluationSummary(): Promise<EvaluationSummary | null> {
  if (USE_MOCK) return null
  try {
    return await request<EvaluationSummary>('/evaluation/summary')
  } catch {
    return null
  }
}

/** 当前账号的工作空间列表；侧栏切换器据此渲染。 */export async function listWorkspaces(): Promise<WorkspaceSummary[]> {
  if (USE_MOCK) {
    return [{ workspace_id: 'workspace_mock', name: '演示工作区', role: 'OWNER', is_current: true }]
  }
  return request<WorkspaceSummary[]>('/workspaces')
}

/** 新建工作空间，创建者即 OWNER。 */
export async function createWorkspace(name: string): Promise<WorkspaceSummary> {
  if (USE_MOCK) {
    return { workspace_id: `workspace_${Date.now()}`, name, role: 'OWNER', is_current: false }
  }
  return request<WorkspaceSummary>('/workspaces', {
    method: 'POST',
    body: JSON.stringify({ name }),
  })
}

/**
 * 申请重置密码。
 *
 * 后端**无论邮箱是否注册过都返回 202**，所以界面不能拿它判断账号是否存在，
 * 也不应该给出「该邮箱未注册」这类提示——那等于把接口变成账号探测器。
 */
export async function requestPasswordReset(email: string): Promise<PasswordResetAccepted> {
  if (USE_MOCK) {
    return { status: 'accepted', expires_in_seconds: 900, delivery: 'local', code: '123456' }
  }
  return request<PasswordResetAccepted>('/auth/password-reset/request', {
    method: 'POST',
    body: JSON.stringify({ email }),
  })
}

export async function confirmPasswordReset(
  email: string,
  code: string,
  newPassword: string,
): Promise<void> {
  if (USE_MOCK) return
  await request('/auth/password-reset/confirm', {
    method: 'POST',
    body: JSON.stringify({ email, code, new_password: newPassword }),
  })
}

/** 把当前工作空间切到另一个：只改本地记录，后端靠 X-Workspace-ID 识别。 */
export function setCurrentWorkspace(workspaceId: string): void {
  window.localStorage.setItem('evidenceclass.workspace_id', workspaceId)
}

export function currentWorkspaceId(): string | null {
  return window.localStorage.getItem('evidenceclass.workspace_id')
}

/**
 * 彻底退出登录。
 *
 * 只删 token 是不够的：工作区相关的会话状态（事件游标、上次问答 id、选中的
 * 证据）和 React Query 的缓存都还留着，换账号登录后会看到上一个账号的数据。
 * 这里把 ``evidenceclass.*`` 全部清掉，由调用方再清查询缓存并硬跳登录页——
 * 硬跳是为了丢掉内存里的一切组件状态，软跳转做不到这一点。
 */
export function clearSession(): void {
  const keys: string[] = []
  for (let index = 0; index < window.localStorage.length; index += 1) {
    const key = window.localStorage.key(index)
    if (key && key.startsWith('evidenceclass.') && key !== 'evidenceclass.theme') {
      keys.push(key)
    }
  }
  keys.forEach(key => window.localStorage.removeItem(key))
}

// ---------------------------------------------------------------- 工作区成员与策略
// 阶段 13.1 的成员管理面与 13.5 的模型出境开关：这两项此前只有后端接口，
// 界面里没有入口，等于用户无法真正使用。

export type WorkspaceMember = {
  user_id: string
  email: string
  role: string
  created_at?: string | null
}

export type WorkspacePolicy = {
  workspace_id: string
  /** **最终生效**的策略：界面显示与权限判断都以它为准。 */
  egress_policy: string
  /** 工作区显式设置的值；`null` 表示未设置，跟随部署默认。 */
  egress_policy_explicit?: string | null
  /** 生效值来源：`workspace`（工作区显式配置）或 `deployment`（部署默认）。 */
  egress_policy_source?: string
  /** 部署默认值。界面写「跟随服务端默认」时必须能展开成具体值。 */
  deployment_egress_policy?: string
}

/** 部署默认策略的兜底值：与后端 `egress.py` 的代码兜底保持一致（fail-closed）。 */
const FALLBACK_DEPLOYMENT_POLICY = 'local_only'

function mockWorkspacePolicy(explicit: string | null): WorkspacePolicy {
  const deployment = FALLBACK_DEPLOYMENT_POLICY
  return {
    workspace_id: 'workspace_mock',
    egress_policy: explicit ?? deployment,
    egress_policy_explicit: explicit,
    egress_policy_source: explicit ? 'workspace' : 'deployment',
    deployment_egress_policy: deployment,
  }
}

export async function listWorkspaceMembers(): Promise<WorkspaceMember[]> {
  if (USE_MOCK) return []
  return request<WorkspaceMember[]>('/workspace/members')
}

export async function addWorkspaceMember(
  email: string,
  role: string,
): Promise<WorkspaceMember> {
  if (USE_MOCK) return { user_id: 'mock-member', email, role }
  return request<WorkspaceMember>('/workspace/members', {
    method: 'POST',
    body: JSON.stringify({ email, role }),
  })
}

export async function updateWorkspaceMember(
  userId: string,
  email: string,
  role: string,
): Promise<{ user_id: string; role: string }> {
  if (USE_MOCK) return { user_id: userId, role }
  return request<{ user_id: string; role: string }>(`/workspace/members/${userId}`, {
    method: 'PATCH',
    body: JSON.stringify({ email, role }),
  })
}

export async function removeWorkspaceMember(userId: string): Promise<void> {
  if (USE_MOCK) return
  await request(`/workspace/members/${userId}`, { method: 'DELETE' })
}

export async function getWorkspacePolicy(): Promise<WorkspacePolicy> {
  if (USE_MOCK) return mockWorkspacePolicy(null)
  return request<WorkspacePolicy>('/workspace/policy')
}

/**
 * 更新工作区出境策略。
 *
 * 传 `null` 表示**清除**工作区设置、回到跟随部署默认——这是一次独立操作，
 * 不是「设为某个值」的特例：用户从「只允许本地」改回「跟随服务端」之后，
 * 服务端再调整默认值应当继续对它生效。
 */
export async function updateWorkspacePolicy(
  egressPolicy: string | null,
): Promise<WorkspacePolicy> {
  if (USE_MOCK) return mockWorkspacePolicy(egressPolicy)
  return request<WorkspacePolicy>('/workspace/policy', {
    method: 'PUT',
    body: JSON.stringify({ egress_policy: egressPolicy }),
  })
}

// ---------------------------------------------------------------- 模型选择

/**
 * 目录里的一个可选模型。
 *
 * 「免费与否」与「能不能读图」是选型时决定性的两条信息，因此都在这里如实
 * 标出，而不是让用户去读文档。
 */
export type ModelOption = {
  id: string
  label: string
  provider: string
  capability: 'text' | 'vision'
  free: boolean
  /** 调用是否会把数据发到本机之外。 */
  external: boolean
  context_window: number
  max_output_tokens: number
  summary: string
  /** 免费档参考并发数（第三方统计，官方控制台为准）。 */
  advisory_concurrency?: number | null
  deprecated?: boolean
  superseded_by?: string | null
  billing_hint?: string
  requires_api_key?: boolean
  /** 非空表示这条来自工作区自己填的端点。 */
  endpoint_id?: string | null
}

/** 一条自建端点。**不含密钥**：后端只回「填过没有」。 */
export type ModelEndpoint = {
  id: string
  label: string
  base_url: string
  text_model: string | null
  vision_model: string | null
  has_api_key: boolean
}

export type ModelEndpointInput = {
  label: string
  base_url: string
  api_key: string
  text_model: string | null
  vision_model: string | null
}

export type ModelCatalog = {
  workspace_id: string
  text_models: ModelOption[]
  vision_models: ModelOption[]
  /** 当前生效的模型（已应用默认值回退）。 */
  chat_model: string
  vision_model: string
  /** 用户显式选过的值；null 表示跟随默认。 */
  selected_chat_model: string | null
  selected_vision_model: string | null
  glm_api_key_configured: boolean
  glm_base_url: string
  local_qwen_configured: boolean
  funasr_base_url: string
  egress_policy: string
  /** 该工作区已保存的自建端点。 */
  endpoints?: ModelEndpoint[]
}

export type ModelCheckResult = {
  ok: boolean
  model: string
  capability: string
  detail: string
  latency_ms?: number | null
}

/** Mock 模式下也给出可用的目录，避免设置页在离线演示时整块空白。 */
function mockCatalog(): ModelCatalog {
  const glmText: ModelOption[] = [
    {
      id: 'glm-4-flash-250414',
      label: 'GLM-4-Flash-250414',
      provider: 'zhipu-glm',
      capability: 'text',
      free: true,
      external: true,
      context_window: 128_000,
      max_output_tokens: 16_000,
      summary: '免费，响应快，输出稳定。',
    },
    {
      id: 'glm-4.7-flash',
      label: 'GLM-4.7-Flash',
      provider: 'zhipu-glm',
      capability: 'text',
      free: true,
      external: true,
      context_window: 200_000,
      max_output_tokens: 128_000,
      summary: '免费，窗口更大，但更慢。',
    },
  ]
  const glmVision: ModelOption[] = [
    {
      id: 'glm-4v-flash',
      label: 'GLM-4V-Flash',
      provider: 'zhipu-glm',
      capability: 'vision',
      free: true,
      external: true,
      context_window: 16_000,
      max_output_tokens: 1_024,
      summary: '免费，响应快，输出干净。',
    },
  ]
  const offline: ModelOption[] = [
    {
      id: 'offline-deterministic',
      label: '确定性占位（离线）',
      provider: 'deterministic',
      capability: 'text',
      free: true,
      external: false,
      context_window: 8_000,
      max_output_tokens: 1_024,
      summary: '输出固定、可复现，用于跑通链路。',
      requires_api_key: false,
    },
  ]
  return {
    workspace_id: 'workspace_mock',
    text_models: [...glmText, ...offline],
    vision_models: [
      ...glmVision,
      { ...offline[0], capability: 'vision' as const },
    ],
    chat_model: 'glm-4-flash-250414',
    vision_model: 'glm-4v-flash',
    selected_chat_model: null,
    selected_vision_model: null,
    glm_api_key_configured: false,
    glm_base_url: 'https://open.bigmodel.cn/api/paas/v4',
    local_qwen_configured: false,
    funasr_base_url: '',
    egress_policy: 'local_only',
  }
}

export async function getModels(): Promise<ModelCatalog> {
  if (USE_MOCK) return mockCatalog()
  return request<ModelCatalog>('/models')
}

/**
 * 更新工作区的模型选择。
 *
 * 两个字段都传：`null` 表示「该能力改回跟随默认」。刻意不做部分更新，
 * 否则「我到底改了什么」会变得依赖于读实现。
 */
export async function updateModels(
  chatModel: string | null,
  visionModel: string | null,
): Promise<ModelCatalog> {
  if (USE_MOCK) {
    const catalog = mockCatalog()
    return {
      ...catalog,
      selected_chat_model: chatModel,
      selected_vision_model: visionModel,
      chat_model: chatModel ?? catalog.chat_model,
      vision_model: visionModel ?? catalog.vision_model,
    }
  }
  return request<ModelCatalog>('/models', {
    method: 'PUT',
    body: JSON.stringify({ chat_model: chatModel, vision_model: visionModel }),
  })
}

/** 对某个模型发一次最小请求，确认它真的可用。 */
export async function checkModel(
  model: string,
  capability: 'text' | 'vision',
): Promise<ModelCheckResult> {
  if (USE_MOCK) {
    return { ok: true, model, capability, detail: '离线示例模式，未实际调用', latency_ms: 0 }
  }
  return request<ModelCheckResult>('/models/check', {
    method: 'POST',
    body: JSON.stringify({ model, capability }),
  })
}

/**
 * 保存一条自建端点（OpenAI 兼容）。
 *
 * 保存后需要重新拉一次目录：新端点会以 `custom:<id>:<capability>` 的形式
 * 出现在模型下拉里，而目录是服务端派生的，前端不自己拼。
 */
export async function createModelEndpoint(
  input: ModelEndpointInput,
): Promise<ModelEndpoint> {
  if (USE_MOCK) {
    return {
      id: `mock-${Date.now()}`,
      label: input.label,
      base_url: input.base_url,
      text_model: input.text_model,
      vision_model: input.vision_model,
      has_api_key: Boolean(input.api_key),
    }
  }
  return request<ModelEndpoint>('/model-endpoints', {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

export async function updateModelEndpoint(
  endpointId: string,
  input: ModelEndpointInput,
): Promise<ModelEndpoint> {
  if (USE_MOCK) {
    return {
      id: endpointId,
      label: input.label,
      base_url: input.base_url,
      text_model: input.text_model,
      vision_model: input.vision_model,
      has_api_key: Boolean(input.api_key),
    }
  }
  return request<ModelEndpoint>(`/model-endpoints/${endpointId}`, {
    method: 'PUT',
    body: JSON.stringify(input),
  })
}

/** 删除端点。正被选为当前模型时后端会拒绝（409），界面要把原因原样说出来。 */
export async function deleteModelEndpoint(endpointId: string): Promise<void> {
  if (USE_MOCK) return
  await request<void>(`/model-endpoints/${endpointId}`, { method: 'DELETE' })
}

/**
 * 清除与「上一个工作区」绑定的本地状态。
 *
 * 换账号后若还留着旧工作区的会话 id 与事件游标，轻则页面空转（后端会以 403
 * 拒绝越权的工作区），重则把上一次的问答记录展示给新用户。登录/注册成功后
 * 必须调用一次。
 */
export function resetWorkspaceScopedState(): void {
  const stale: string[] = []
  for (let index = 0; index < window.localStorage.length; index += 1) {
    const key = window.localStorage.key(index)
    if (!key) continue
    if (
      key.startsWith('evidenceclass.last_event.') ||
      key.startsWith('evidenceclass.conversation_id') ||
      key === 'evidenceclass.selected_evidence'
    ) {
      stale.push(key)
    }
  }
  stale.forEach(key => window.localStorage.removeItem(key))
}

export type Conversation = {
  conversation_id: string
  workspace_id: string
  job_id?: string
  title: string
  summary_version: number
  summary?: Record<string, unknown> | null
  created_at?: string
  updated_at?: string
}

export async function createConversation(title: string, jobId?: string): Promise<Conversation> {
  if (USE_MOCK) {
    const conversationId = `conversation_${Date.now()}`
    mockConversationMessages.set(conversationId, [])
    const conversation = {
      conversation_id: conversationId,
      workspace_id: 'workspace_mock',
      job_id: jobId,
      title,
      summary_version: 0,
    }
    mockConversations.set(conversationId, conversation)
    return conversation
  }
  return request<Conversation>('/conversations', {
    method: 'POST',
    body: JSON.stringify({ title, job_id: jobId ?? null }),
  })
}

export async function listConversations(jobId?: string): Promise<Conversation[]> {
  if (USE_MOCK) return [...mockConversations.values()].filter(item => !jobId || item.job_id === jobId)
  const suffix = jobId ? `?job_id=${encodeURIComponent(jobId)}` : ''
  return request<Conversation[]>(`/conversations${suffix}`)
}

export async function listMessages(conversationId: string): Promise<ConversationMessage[]> {
  if (USE_MOCK) return [...(mockConversationMessages.get(conversationId) ?? [])]
  return request<ConversationMessage[]>(`/conversations/${conversationId}/messages`)
}

export async function askReport(conversationId: string, content: string): Promise<Answer> {
  if (USE_MOCK) {
    // The offline adapter exposes both grounded and unavailable paths.  A
    // clearly marked request lets E2E/demo checks exercise the refusal state
    // without pretending that evidence exists.
    const unavailable = /证据不足|无证据|无法判断|猜测/.test(content)
    const citations: Citation[] = unavailable ? [] : mockAnswerCitations
    const answer = citations.length
      ? `基于当前任务证据：${citations.map(item => item.fact).join('；')}。该回答仅描述可见事实。`
      : '证据不足，无法判断。请先完成分析或补充授权材料。'
    const boundary = { conversation_id: conversationId, allowed_sources: ['evidence_items'], limitations: ['仅基于当前任务证据'] }
    const userMessage: ConversationMessage = {
      message_id: `message_${Date.now()}_u`, conversation_id: conversationId, role: 'user', content,
      citations: [], evidence_available: false, source: 'user', limitations: [], boundary,
    }
    const assistantMessage: ConversationMessage = {
      message_id: `message_${Date.now()}_a`, conversation_id: conversationId, role: 'assistant', content: answer,
      citations, evidence_available: citations.length > 0, source: citations.length ? 'deterministic/mock' : 'unavailable_fallback',
      limitations: citations.length ? ['仅基于当前任务证据'] : ['当前任务没有可用证据'], boundary,
    }
    const stored = mockConversationMessages.get(conversationId) ?? []
    mockConversationMessages.set(conversationId, [...stored, userMessage, assistantMessage])
    return { conversation_id: conversationId, user_message: userMessage, assistant_message: assistantMessage,
      answer, citations, evidence_available: citations.length > 0, source: assistantMessage.source ?? 'deterministic/mock',
      limitations: assistantMessage.limitations, boundary, summary_version: 1 }
  }
  return request<Answer>(`/conversations/${conversationId}/ask`, {
    method: 'POST',
    body: JSON.stringify({ content }),
  })
}

export async function getConversationSummary(conversationId: string): Promise<Record<string, unknown>> {
  if (USE_MOCK) {
    const messages = mockConversationMessages.get(conversationId) ?? []
    return {
      conversation_id: conversationId,
      version: Math.ceil(messages.length / 2),
      summary: messages.map(message => `${message.role}: ${message.content}`).join('\n') || '暂无会话摘要。',
    }
  }
  return request<Record<string, unknown>>(`/conversations/${conversationId}/summary`)
}

export type FeedbackPayload = {
  decision: 'APPROVED' | 'REJECTED' | 'MODIFIED' | 'MATERIALS_REQUESTED'
  reason: string
  original_observation?: Record<string, unknown>
  revised_observation?: Record<string, unknown>
  evidence_ids?: string[]
}

export async function submitFeedback(jobId: string, payload: FeedbackPayload): Promise<ReviewItem> {
  if (USE_MOCK) {
    return {
      review_id: `review_${Date.now()}`,
      job_id: jobId,
      status: 'DECIDED',
      decision: payload.decision,
      reason: payload.reason,
      revision: 1,
      original_observation: payload.original_observation ?? {},
      revised_observation: payload.revised_observation,
      evidence_ids: payload.evidence_ids ?? [],
    }
  }
  return request<ReviewItem>(`/jobs/${jobId}/feedback`, { method: 'POST', body: JSON.stringify(payload) })
}

export async function listReviewItems(filters: { jobId?: string; decision?: string; reviewerId?: string } = {}): Promise<ReviewItem[]> {
  if (USE_MOCK) return mockReviewItems.filter(item => !filters.jobId || item.job_id === filters.jobId)
  const query = new URLSearchParams()
  if (filters.jobId) query.set('job_id', filters.jobId)
  if (filters.decision) query.set('decision', filters.decision)
  if (filters.reviewerId) query.set('reviewer_id', filters.reviewerId)
  const suffix = query.toString() ? `?${query.toString()}` : ''
  return request<ReviewItem[]>(`/review-items${suffix}`)
}

export async function getReviewStats(jobId?: string): Promise<Record<string, unknown>> {
  if (USE_MOCK) return { total: 0, pending: 0, decided: 0, by_decision: {} }
  return request<Record<string, unknown>>(`/review-items/stats${jobId ? `?job_id=${encodeURIComponent(jobId)}` : ''}`)
}

export async function getReviewAudit(reviewId: string): Promise<Array<Record<string, unknown>>> {
  if (USE_MOCK) return []
  return request<Array<Record<string, unknown>>>(`/review-items/${reviewId}/audit`)
}

export async function decideReview(reviewId: string, decision: 'APPROVED' | 'REJECTED' | 'MODIFIED' | 'MATERIALS_REQUESTED', note = '', revisedObservation?: Record<string, unknown>): Promise<Record<string, unknown>> {
  if (USE_MOCK) {
    const item = mockReviewItems.find(value => value.review_id === reviewId)
    if (item) { item.status = 'DECIDED'; item.decision = decision; item.reason = note; item.revised_observation = revisedObservation ?? null; item.revision += 1 }
    return { review_id: reviewId, status: 'DECIDED', decision }
  }
  return request<Record<string, unknown>>(`/review-items/${reviewId}/decision`, { method: 'POST', body: JSON.stringify({ decision, note, revised_observation: revisedObservation }) })
}

export async function createJob(title: string, mode: Job['mode']): Promise<Job> {
  if (!USE_MOCK) {
    // 标题留空就交给后端推导（文件名 → 目标 → 模式 + 时间）。前端不再塞
    // 「未命名课堂分析」这种占位串——一旦落库，侧栏就会出现一排同名任务。
    const trimmed = title.trim()
    const payload: CreateJobRequest = {
      mode: mode.toLowerCase() as CreateJobRequest['mode'],
      goal: trimmed || '分析课堂素材中的可见行为',
      metadata: trimmed ? { title: trimmed } : {},
    }
    const raw = await request<JobResponse>('/jobs', { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify(payload) })
    return {
      id: String(raw.job_id),
      // 用后端回的标题：它已经做过占位串过滤与兜底。
      title: String((raw as unknown as Record<string, unknown>).title ?? '') || '分析任务',
      mode,
      status: String(raw.status ?? 'QUEUED').toUpperCase() as Job['status'],
      progress: Number(raw.progress ?? 0),
      createdAt: String(raw.created_at ?? ''),
      evidenceCount: Number((raw as unknown as Record<string, unknown>).evidence_count ?? 0),
    }
  }
  const job: Job = { id: `job_${Math.random().toString(16).slice(2, 8)}`, title, mode, status: 'QUEUED', progress: 0, createdAt: '刚刚', evidenceCount: 0 }
  mockJobs.unshift(job)
  return job
}

export type JobEvent = { eventId: number; type: string; payload: Record<string, unknown> }

/**
 * 让事件流收尾的事件类型。
 *
 * 与后端 ``apps/api/event_bus.py`` 的 ``TERMINAL_EVENT_TYPES`` 一一对应：
 * 收到其中任意一条说明任务已经进入终态，服务端会主动关闭流。
 */
export const TERMINAL_EVENT_TYPES: ReadonlySet<string> = new Set([
  'job.succeeded',
  'job.failed',
  'job.cancelled',
  'job.needs_review',
])

export type JobEventStreamState = 'connecting' | 'open' | 'reconnecting' | 'closed'

/**
 * 订阅一条任务的实时事件流，断线自动重连。
 *
 * 原先这个函数只在页面挂载时连一次：服务端重启、代理掐断、网络抖动之后
 * 流就永久断了，而调用方只把异常吞掉，界面从此只能靠轮询——这正是日志里
 * 请求不断重复的根源之一。现在把重连做进这里，调用方拿到的是「一直活着」
 * 的订阅，并可通过 state 回调提示连接状况。
 *
 * 断点续传靠 ``Last-Event-ID``：游标写进 localStorage，即使刷新页面，
 * 重连后也不会重复收到已经处理过的事件。
 */
export async function streamJobEvents(
  jobId: string,
  onEvent: (event: JobEvent) => void,
  options: {
    signal?: AbortSignal
    onState?: (state: JobEventStreamState) => void
    /** 服务端正常结束（收到 done / 流自然读完）时调用，调用方据此停止重连。 */
    onDone?: () => void
  } = {},
): Promise<void> {
  if (USE_MOCK) return
  const { signal, onState, onDone } = options
  let attempt = 0
  while (!signal?.aborted) {
    onState?.(attempt === 0 ? 'connecting' : 'reconnecting')
    try {
      const finished = await readJobEventStream(jobId, onEvent, signal)
      attempt = 0
      if (finished) {
        onState?.('closed')
        onDone?.()
        return
      }
    } catch (error) {
      if (signal?.aborted) break
      // 令牌失效由 rawRequest 统一广播并清会话，这里不再重试，否则会在
      // 登录页门口空转。
      if (error instanceof Error && error.message.includes('登录状态已失效')) break
      // 4xx 是「这个任务确实不能订阅」，重连没有意义；5xx / 网络错误才退避重试。
      if (/（4\d\d）/.test(error instanceof Error ? error.message : '')) break
    }
    if (signal?.aborted) break
    attempt += 1
    onState?.('reconnecting')
    const delay = Math.min(1_000 * 2 ** Math.min(attempt, 4), 15_000)
    await sleep(delay, signal)
  }
  onState?.('closed')
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise(resolve => {
    const timer = window.setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    const onAbort = () => {
      window.clearTimeout(timer)
      resolve()
    }
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

/** 读一轮事件流；返回 true 表示服务端主动收尾（应当停止重连）。 */
async function readJobEventStream(
  jobId: string,
  onEvent: (event: JobEvent) => void,
  signal?: AbortSignal,
): Promise<boolean> {
  const lastEventId = window.localStorage.getItem(`evidenceclass.last_event.${jobId}`) ?? '0'
  const response = await rawRequest(`/jobs/${jobId}/events`, {
    headers: { Accept: 'text/event-stream', 'Last-Event-ID': lastEventId },
    signal,
  })
  if (!response.ok) throw new Error(`SSE 请求失败（${response.status}）`)
  if (!response.body) throw new Error('SSE 响应没有 body')
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let finished = false
  while (true) {
    const chunk = await reader.read()
    if (chunk.done) break
    buffer += decoder.decode(chunk.value, { stream: true })
    const blocks = buffer.split('\n\n')
    buffer = blocks.pop() ?? ''
    for (const block of blocks) {
      // 心跳块（": heartbeat"）按 SSE 规范属于注释，跳过即可。
      if (block.startsWith(':')) continue
      const id = block.match(/^id:\s*(\d+)/m)?.[1]
      const type = block.match(/^event:\s*(.+)$/m)?.[1] ?? 'message'
      const data = block.match(/^data:\s*(.+)$/m)?.[1]
      if (!data) continue
      if (id) window.localStorage.setItem(`evidenceclass.last_event.${jobId}`, id)
      const payload = safeParse(data) ?? {}
      // 服务端在任务进入终态后主动收尾，此时不该再重连——重连会被立刻
      // 再次结束，白白多打一串请求。
      if (TERMINAL_EVENT_TYPES.has(type)) finished = true
      onEvent({ eventId: id ? Number(id) : 0, type, payload })
    }
  }
  return finished
}

/** 事件体不是合法 JSON 时不要炸掉整条流——丢掉这一条就够了。 */
function safeParse(data: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(data)
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : null
  } catch {
    return null
  }
}
