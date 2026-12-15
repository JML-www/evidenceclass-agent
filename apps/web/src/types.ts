export type JobStatus =
  | 'CREATED'
  | 'UPLOADING'
  | 'QUEUED'
  | 'RUNNING'
  | 'NEEDS_REVIEW'
  | 'SUCCEEDED'
  | 'FAILED'
  | 'CANCELLED'
export type AnalysisMode = 'IMAGE' | 'VIDEO' | 'STRUCTURED'

/**
 * 失败的结构化描述。由后端失败目录产出，界面按 `action` 渲染处置方式，
 * 不自行猜测「大概是素材的问题」。
 */
export type JobFailureAction =
  | 'RETRY'
  | 'WAIT_AND_RETRY'
  | 'FIX_MEDIA'
  | 'FIX_INPUT'
  | 'RESTART_TO_HEAL'
  | 'CONTACT_SUPPORT'
  | 'NONE'

export type JobFailure = {
  code: string
  category?: string
  retryable?: boolean
  action?: JobFailureAction
  hint?: string
  stage?: string
  message?: string
}

export type Job = {
  id: string
  title: string
  mode: AnalysisMode
  status: JobStatus
  progress: number
  createdAt: string
  duration?: string
  error?: string
  /** 结构化的失败信息；老记录只有 error 时该字段缺省。 */
  failure?: JobFailure
  /** 当前是第几次尝试（1 起算）；大于 1 说明发生了自动重试。 */
  attempt?: number
  evidenceCount: number
}

export type AgentRole = 'observer' | 'calculator' | 'narrator' | 'gate'

export type AgentStep = {
  id: string
  name: string
  label: string
  /** 这一步属于哪个智能体；用来把节点还原成协作链。 */
  role?: AgentRole
  roleLabel?: string
  status: 'completed' | 'running' | 'failed' | 'pending'
  duration?: string
  summary: string
  retryCount: number
  /** 该步骤产物的哈希；用于核对两次运行是否一致，界面上折叠展示。 */
  outputHash?: string
  /** 步骤完成时间（ISO）；列表里显示相对时间。 */
  createdAt?: string
}

export type Evidence = {
  id: string
  /** 时钟读数 ``mm:ss``；空串表示这条证据没有时间点（整段素材的全局观察）。 */
  time: string
  /** 证据对应的秒数；界面据此向 /jobs/{id}/frames 取原始画面并定位播放器。 */
  timestampSec: number | null
  timeEndSec: number | null
  /** 原始来源类型（observation / asr_transcript / ocr_text / …），用于筛选。 */
  sourceType: string
  source: string
  /** 证据来自哪一帧或哪一段的内部编号，作为定位信息展示。 */
  frameRef: string
  tag: string
  region: string
  review: '已确认' | '待复核' | '未知'
  observation: string
  deterministic: string
  /** 模型自己给出的适用边界，逐条展示。 */
  limitations: string[]
  explanation: string
  /** 模型未给置信度时为 null，界面显示「未提供」而不是 0%。 */
  confidence: number | null
}

export type Citation = {
  evidence_id?: string
  citation_id?: string
  source_ref?: string
  document_id?: string
  chunk_id?: string
  page?: number
  version?: string
  fact?: string
  limitations?: string[]
}

export type ConversationMessage = {
  message_id: string
  conversation_id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  citations: Citation[]
  evidence_available: boolean
  source?: string
  limitations: string[]
  boundary: Record<string, unknown>
  created_at?: string
}

export type Answer = {
  conversation_id: string
  user_message: ConversationMessage
  assistant_message: ConversationMessage
  answer: string
  citations: Citation[]
  evidence_available: boolean
  source: string
  limitations: string[]
  boundary: Record<string, unknown>
  summary_version: number
}

export type ReviewItem = {
  review_id: string
  job_id: string
  status: string
  decision?: string | null
  reason: string
  reviewer_id?: string | null
  revision: number
  original_observation: Record<string, unknown>
  revised_observation?: Record<string, unknown> | null
  evidence_ids: string[]
  created_at?: string
  decided_at?: string | null
}
