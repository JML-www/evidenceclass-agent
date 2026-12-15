import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  askReport,
  completeUpload,
  createConversation,
  createJob,
  downloadArtifact,
  getRun,
  initUpload,
  listConversations,
  listJobArtifacts,
  listMessages,
  openArtifactInTab,
  readArtifactJson,
  sha256Hex,
  startJob,
  streamJobEvents,
  uploadToSignedUrl,
} from '../../api/client'
import type { Conversation, JobArtifact } from '../../api/client'
import { BrandMark } from '../../components'
import type { Citation, ConversationMessage } from '../../types'
import { ARTIFACT_META, artifactFilename, formatBytes, formatMetricValue } from './resultFormat'
import './chat.css'

/** 后端还会再校验一次；这里只是先给出可读的失败提示。 */
const MAX_UPLOAD_BYTES = 200 * 1024 * 1024

/**
 * 事件类型 → 人话。
 *
 * 只翻译后端真实会发出的类型，未登记的原样显示——猜一个漂亮名字的代价是
 * 界面显示的阶段和实际发生的对不上。
 */
const EVENT_LABELS: Record<string, string> = {
  'agent.run.started': '启动智能体',
  'job.artifacts.published': '发布产物',
  'job.claims.blocked': '校验门拦截，未发布',
  'job.claims.unchecked': '未产出可核查结论',
  'job.frames.skipped': '部分帧观察失败已跳过',
  'job.speech.skipped': '语音转写已跳过',
  'job.text.skipped': '画面文字识别已跳过',
  'job.succeeded': '分析完成',
  'job.needs_review': '转人工复核',
  'job.failed': '分析失败',
  'job.cancelled': '已取消',
}

type Skill = 'analyze' | 'qa'

/** 三智能体角色 + 校验门。与后端 `runtime._NODE_ROLE` 保持同一套 id。 */
type RoleId = 'observer' | 'calculator' | 'narrator' | 'gate'

const ROLE_VIEW: Array<{ id: RoleId; name: string; hint: string }> = [
  { id: 'observer', name: '观测者', hint: '看画面、听声音，只描述不写数字' },
  { id: 'calculator', name: '计算者', hint: '从观测算指标，不调模型' },
  { id: 'narrator', name: '表述者', hint: '写结论，不引入新数字' },
  { id: 'gate', name: '校验门', hint: '逐条核对，不通过就不发布' },
]

const ROLE_NAME: Record<RoleId, string> = {
  observer: '观测者',
  calculator: '计算者',
  narrator: '表述者',
  gate: '校验门',
}

const ROLE_IDS = new Set<string>(ROLE_VIEW.map(item => item.id))

type Step = {
  key: string
  label: string
  detail?: string
  state: 'done' | 'running' | 'failed'
  role?: RoleId
}

/** 一次运行的最终状态。必须区分「成功」和「被校验门拦下」——两者的产物含义不同。 */
type RunStatus = 'succeeded' | 'review' | 'blocked' | 'failed'

const RESULT_STATUS_TEXT: Record<RunStatus, string> = {
  succeeded: '已完成',
  review: '转人工复核',
  blocked: '结论被拦截',
  failed: '执行失败',
}

/** 与 `result_builder.SUMMARY_METRICS` 对齐。顺序即界面顺序。 */
const METRIC_VIEW: Array<{ key: string; label: string }> = [
  { key: 'focus', label: '注意力' },
  { key: 'interaction', label: '互动' },
  { key: 'participation', label: '任务参与' },
  { key: 'teacherGuidance', label: '教师引导' },
  { key: 'abnormalRate', label: '异常比例' },
]

type ResultSummary = {
  status: RunStatus
  mode: string | null
  metrics: Record<string, number | null>
  overall: number | null
  evidenceCount: number
  actionCount: number
  artifacts: JobArtifact[]
  /** 结果 JSON 读取失败的原因。产物列表仍要显示，不能因为指标读不到就整卡报废。 */
  metricsError: string | null
}

type Block =
  | { id: string; kind: 'user'; text: string }
  | { id: string; kind: 'trace'; steps: Step[]; progress: number | null; running: boolean }
  | {
      id: string
      kind: 'result'
      loading: boolean
      summary: ResultSummary | null
      error: string | null
    }
  | { id: string; kind: 'assistant'; message: ConversationMessage }

const SKILLS: Array<{ id: Skill; name: string; description: string; needsFile: boolean }> = [
  {
    id: 'analyze',
    name: '课堂分析',
    description: '对上传的课堂素材做观测、计算与校验，产出报告',
    needsFile: true,
  },
  {
    id: 'qa',
    name: '证据问答',
    description: '基于已完成任务的证据回答，回答只引用真实证据',
    needsFile: false,
  },
]

function resultBlockId(jobId: string): string {
  return `result-${jobId}`
}

function buildResultBlock(
  jobId: string,
  loading: boolean,
  summary: ResultSummary | null,
  error: string | null,
): Block {
  return { id: resultBlockId(jobId), kind: 'result', loading, summary, error }
}

const PANEL_PREF_KEY = 'evidenceclass.chat.panels'

/** 窄屏判定与 chat.css 的断点保持一致（900px）。 */
function isNarrowScreen(): boolean {
  return typeof window !== 'undefined' && window.matchMedia('(max-width: 900px)').matches
}

/** 侧栏开合偏好。读不到就按传进来的默认值，不要因为 localStorage 坏了整页打不开。 */
function readPanelPref(key: 'side' | 'panel', fallback: boolean): boolean {
  try {
    const raw = window.localStorage.getItem(PANEL_PREF_KEY)
    if (!raw) return fallback
    const parsed = JSON.parse(raw) as Record<string, unknown>
    return typeof parsed[key] === 'boolean' ? (parsed[key] as boolean) : fallback
  } catch {
    return fallback
  }
}

/**
 * 读一次任务的结果。
 *
 * 指标与产物是确定性产出，**不能只依赖模型回答**：模型完全可能因为证据不足
 * 而答得含糊，但用户仍需看到实际算了什么、有哪些文件。所以结果卡独立于回答。
 */
async function fetchResultSummary(jobId: string, status: RunStatus): Promise<ResultSummary> {
  const artifacts = await listJobArtifacts(jobId)
  const jsonArtifact = artifacts.find(item => item.kind === 'analysis_result')
  let metrics: Record<string, number | null> = {}
  let overall: number | null = null
  let evidenceCount = 0
  let actionCount = 0
  let mode: string | null = null
  let metricsError: string | null = null

  if (jsonArtifact) {
    try {
      const data = await readArtifactJson<{
        analysisMode?: string
        summary?: { metrics?: Record<string, number | null>; overall?: number | null }
        evidence?: unknown[]
        actions?: unknown[]
      }>(jsonArtifact.download_url)
      metrics = data.summary?.metrics ?? {}
      overall = data.summary?.overall ?? null
      evidenceCount = data.evidence?.length ?? 0
      actionCount = data.actions?.length ?? 0
      mode = data.analysisMode ?? null
    } catch (cause) {
      // 本地模式的产物存在内存对象存储里，进程重启后行还在、内容没了。
      // 这时指标读不出来，但「有哪些产物、能不能下载」仍是有效信息。
      metricsError = cause instanceof Error ? cause.message : '无法读取结果文件'
    }
  } else if (artifacts.length > 0) {
    metricsError = '本次运行没有 analysis_result 产物'
  }

  return { status, mode, metrics, overall, evidenceCount, actionCount, artifacts, metricsError }
}

export function ChatPage() {
  const [conversations, setConversations] = useState<Conversation[]>([])
  const [activeId, setActiveId] = useState<string | null>(null)
  const [jobId, setJobId] = useState<string | null>(null)
  const [blocks, setBlocks] = useState<Block[]>([])
  const [draft, setDraft] = useState('')
  const [attachments, setAttachments] = useState<File[]>([])
  const [skill, setSkill] = useState<Skill>('analyze')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [panelTab, setPanelTab] = useState<'evidence' | 'artifacts'>('evidence')
  // 两侧栏默认展开（大屏信息密度高），但用户点了就记住——一直挂着三栏确实累赘。
  // 窄屏默认收起两侧：390px 放不下「会话 + 对话 + 证据」三栏，
  // 强行并排的结果是三列互相挤压、正文逐字换行（曾经就是这样）。
  const [sideOpen, setSideOpen] = useState(() => readPanelPref('side', !isNarrowScreen()))
  const [panelOpen, setPanelOpen] = useState(() => readPanelPref('panel', !isNarrowScreen()))

  const fileInputRef = useRef<HTMLInputElement>(null)
  const threadRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  const activeConversation = useMemo(
    () => conversations.find(item => item.conversation_id === activeId) ?? null,
    [conversations, activeId],
  )

  const citations = useMemo<Citation[]>(() => {
    const seen = new Set<string>()
    const collected: Citation[] = []
    for (const block of blocks) {
      if (block.kind !== 'assistant') continue
      for (const citation of block.message.citations ?? []) {
        const key = citation.evidence_id ?? citation.citation_id ?? citation.fact ?? ''
        if (!key || seen.has(key)) continue
        seen.add(key)
        collected.push(citation)
      }
    }
    return collected
  }, [blocks])

  /** 最近一次结果卡。产物栏与下载都从这里取，避免出现「卡片有、右栏空」的错位。 */
  const latestResult = useMemo<ResultSummary | null>(() => {
    for (let index = blocks.length - 1; index >= 0; index -= 1) {
      const block = blocks[index]
      if (block.kind === 'result' && block.summary) return block.summary
    }
    return null
  }, [blocks])

  const artifacts = latestResult?.artifacts ?? []

  const canSend =
    !busy &&
    draft.trim().length > 0 &&
    (skill === 'qa' ? Boolean(jobId) : attachments.length > 0)

  useEffect(() => {
    const node = threadRef.current
    if (node) node.scrollTop = node.scrollHeight
  }, [blocks])

  useEffect(() => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 200)}px`
  }, [draft])

  useEffect(() => {
    try {
      window.localStorage.setItem(
        PANEL_PREF_KEY,
        JSON.stringify({ side: sideOpen, panel: panelOpen }),
      )
    } catch {
      // 隐私模式下 localStorage 可能不可写。偏好没记住不影响使用，不打扰用户。
    }
  }, [sideOpen, panelOpen])

  const togglePanel = useCallback((which: 'side' | 'panel') => {
    if (which === 'side') setSideOpen(value => !value)
    else setPanelOpen(value => !value)
  }, [])

  const loadConversations = useCallback(async () => {
    try {
      setConversations(await listConversations())
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '无法加载会话列表')
    }
  }, [])

  useEffect(() => {
    void loadConversations()
  }, [loadConversations])

  /**
   * 拉取并渲染结果卡。
   *
   * 先插入占位块再替换：产物读取要走对象存储，可能比事件流收尾慢几百毫秒，
   * 没有占位就会先闪一下「空白」再出现卡片。
   */
  const refreshResult = useCallback(async (id: string, status: RunStatus) => {
    const blockId = resultBlockId(id)
    setBlocks(previous =>
      previous.some(block => block.id === blockId)
        ? previous
        : [...previous, buildResultBlock(id, true, null, null)],
    )
    try {
      const summary = await fetchResultSummary(id, status)
      setBlocks(previous =>
        previous.map(block =>
          block.id === blockId ? buildResultBlock(id, false, summary, null) : block,
        ),
      )
    } catch (cause) {
      setBlocks(previous =>
        previous.map(block =>
          block.id === blockId
            ? buildResultBlock(
                id,
                false,
                null,
                cause instanceof Error ? cause.message : '无法读取本次产物',
              )
            : block,
        ),
      )
    }
  }, [])

  const openConversation = useCallback(
    async (conversation: Conversation) => {
      setActiveId(conversation.conversation_id)
      setJobId(conversation.job_id ?? null)
      setError(null)
      setSkill(conversation.job_id ? 'qa' : 'analyze')
      setPanelTab(conversation.job_id ? 'artifacts' : 'evidence')
      try {
        const messages = await listMessages(conversation.conversation_id)
        setBlocks(
          messages.map(message =>
            message.role === 'user'
              ? { id: message.message_id, kind: 'user', text: message.content }
              : { id: message.message_id, kind: 'assistant', message },
          ),
        )
        if (conversation.job_id) {
          // 历史会话重开也必须能看到产物，否则「跑完了却拿不到数据」这个
          // 问题只在当前会话里消失，换个入口又出现。
          const { job } = await getRun(conversation.job_id)
          const status: RunStatus =
            job.status === 'NEEDS_REVIEW'
              ? 'review'
              : job.status === 'FAILED' || job.status === 'CANCELLED'
                ? 'failed'
                : 'succeeded'
          await refreshResult(conversation.job_id, status)
        }
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : '无法加载消息')
        setBlocks([])
      }
    },
    [refreshResult],
  )

  /** 只提问，不触发分析。 */
  const ask = useCallback(
    async (text: string, conversationId?: string) => {
      const target = conversationId ?? activeId
      if (!target) throw new Error('请先选择一个会话')
      const answer = await askReport(target, text)
      setBlocks(previous => [
        ...previous,
        { id: answer.assistant_message.message_id, kind: 'assistant', message: answer.assistant_message },
      ])
    },
    [activeId],
  )

  /** 上传素材 → 建任务 → 执行 → 用用户自己的提示词追问。 */
  const runAnalysis = useCallback(
    async (prompt: string, files: File[]) => {
      const traceId = `trace-${Date.now()}`
      setBlocks(previous => [
        ...previous,
        { id: `u-${Date.now()}`, kind: 'user', text: prompt },
        { id: traceId, kind: 'trace', steps: [], progress: 0, running: true },
      ])

      const patchTrace = (patch: (block: Block) => Block) => {
        setBlocks(previous =>
          previous.map(block => (block.id === traceId ? patch(block) : block)),
        )
      }
      const pushStep = (step: Step) => {
        patchTrace(block => {
          if (block.kind !== 'trace') return block
          if (block.steps.some(item => item.key === step.key)) return block
          return { ...block, steps: [...block.steps, step] }
        })
      }

      try {
        const first = files[0]
        const mime = first.type || 'application/octet-stream'
        const mode = mime.startsWith('image/') ? 'IMAGE' : 'VIDEO'

        pushStep({ key: 'create', label: '创建分析任务', detail: first.name, state: 'done' })
        // 用户的提示词就是这次分析的目标，不再由系统预设。
        const job = await createJob(prompt.slice(0, 60), mode)
        setJobId(job.id)

        for (const [index, file] of files.entries()) {
          if (file.size > MAX_UPLOAD_BYTES) {
            throw new Error(`「${file.name}」超过 ${Math.round(MAX_UPLOAD_BYTES / 1024 / 1024)}MB 上限`)
          }
          pushStep({
            key: `upload-${index}`,
            label: `上传素材 ${index + 1}/${files.length}`,
            detail: `${file.name} · ${(file.size / 1024 / 1024).toFixed(1)} MB`,
            state: 'done',
          })
          const fileMime = file.type || 'application/octet-stream'
          const ticket = await initUpload(job.id, fileMime, MAX_UPLOAD_BYTES)
          await uploadToSignedUrl(String(ticket.upload_url ?? ''), file, value =>
            patchTrace(block => (block.kind === 'trace' ? { ...block, progress: value } : block)),
          )
          const digest = await sha256Hex(file)
          await completeUpload(job.id, String(ticket.upload_id ?? ''), file.size, digest)
        }

        pushStep({ key: 'start', label: '启动观测与计算', state: 'done' })
        await startJob(job.id)

        const liveKey = `live-${Date.now()}`
        patchTrace(block =>
          block.kind === 'trace'
            ? { ...block, steps: [...block.steps, { key: liveKey, label: '执行中', state: 'running' }] }
            : block,
        )

        // 最终状态必须从事件里读，不能因为流正常结束就假定成功：
        // 「校验门拦截」也是一个正常结束的运行，但它的结论不能当最终结论看。
        let finalStatus: RunStatus = 'succeeded'

        await new Promise<void>(resolve => {
          streamJobEvents(
            job.id,
            event => {
              const progressValue = Number(event.payload?.progress)
              if (Number.isFinite(progressValue)) {
                patchTrace(block => (block.kind === 'trace' ? { ...block, progress: progressValue } : block))
              }
              if (event.type === 'job.succeeded') finalStatus = 'succeeded'
              if (event.type === 'job.needs_review') finalStatus = 'review'
              if (event.type === 'job.claims.blocked') finalStatus = 'blocked'
              if (event.type === 'job.failed') finalStatus = 'failed'
              const failed = event.type === 'job.failed'
              const rolePayload = String(event.payload?.role ?? '')
              const role = ROLE_IDS.has(rolePayload) ? (rolePayload as RoleId) : undefined
              // 节点事件用后端给的中文标签；其它事件走本地词表。未登记的类型原样显示，
              // 不猜名字——猜错会让「界面显示的执行阶段」与「真实发生的」不一致。
              const label =
                event.type === 'agent.node.started'
                  ? String(event.payload?.label ?? EVENT_LABELS[event.type] ?? event.type)
                  : EVENT_LABELS[event.type] ?? event.type
              pushStep({
                key: `e-${event.eventId}`,
                label,
                detail: failed
                  ? String(event.payload?.error_code ?? event.payload?.message ?? '')
                  : undefined,
                state: failed ? 'failed' : 'done',
                role,
              })
            },
            { onDone: resolve },
          ).catch(() => resolve())
        })

        // 收尾：把占位的「执行中」步骤改成终态。
        // 不这么做的话，事件流结束后列表里会永远留一条蓝色脉冲的「执行中」，
        // 看起来像卡住了——这正是「只看到完成、不知道发生了什么」的成因之一。
        patchTrace(block => {
          if (block.kind !== 'trace') return block
          return {
            ...block,
            running: false,
            steps: block.steps.map(step =>
              step.key === liveKey
                ? {
                    ...step,
                    label: RESULT_STATUS_TEXT[finalStatus],
                    state: finalStatus === 'failed' ? 'failed' : 'done',
                  }
                : step,
            ),
          }
        })

        // 结果卡在追问之前插入：指标与产物是确定性产出，不能等模型回答。
        await refreshResult(job.id, finalStatus)

        // 会话与任务绑定，之后可以在同一上下文里继续追问。
        const conversation = await createConversation(prompt.slice(0, 60) || first.name, job.id)
        setConversations(previous => [conversation, ...previous])
        setActiveId(conversation.conversation_id)
        setSkill('qa')
        setPanelTab('artifacts')

        patchTrace(block => (block.kind === 'trace' ? { ...block, running: false } : block))
        // 追问失败不等于分析失败：指标与产物已经产出，把两件事分开报。
        try {
          await ask(prompt, conversation.conversation_id)
        } catch (cause) {
          setError(
            `分析已完成，但基于证据的追问失败：${
              cause instanceof Error ? cause.message : '未知错误'
            }。左侧指标与右侧产物不受影响。`,
          )
        }
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : '执行失败')
        pushStep({
          key: 'error',
          label: '执行中断',
          detail: cause instanceof Error ? cause.message : '',
          state: 'failed',
        })
      } finally {
        patchTrace(block => (block.kind === 'trace' ? { ...block, running: false } : block))
      }
    },
    [ask, refreshResult],
  )

  const submit = useCallback(async () => {
    const prompt = draft.trim()
    if (!prompt || busy) return
    if (skill === 'analyze' && attachments.length === 0) {
      setError('「课堂分析」需要先附上素材；只想提问请切到「证据问答」。')
      return
    }
    if (skill === 'qa' && !jobId) {
      setError('当前没有已绑定的任务，无法基于证据回答。')
      return
    }

    setBusy(true)
    setError(null)
    setDraft('')
    const files = attachments
    setAttachments([])

    try {
      if (skill === 'analyze') {
        await runAnalysis(prompt, files)
      } else {
        setBlocks(previous => [...previous, { id: `u-${Date.now()}`, kind: 'user', text: prompt }])
        await ask(prompt)
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '发送失败')
    } finally {
      setBusy(false)
      textareaRef.current?.focus()
    }
  }, [ask, attachments, busy, draft, jobId, runAnalysis, skill])

  const startFresh = useCallback(() => {
    setActiveId(null)
    setJobId(null)
    setBlocks([])
    setDraft('')
    setAttachments([])
    setError(null)
    setSkill('analyze')
    setPanelTab('evidence')
    requestAnimationFrame(() => textareaRef.current?.focus())
  }, [])

  const onPickFiles = useCallback((event: React.ChangeEvent<HTMLInputElement>) => {
    const picked = Array.from(event.target.files ?? [])
    event.target.value = ''
    if (picked.length === 0) return
    setAttachments(previous => [...previous, ...picked])
    setSkill('analyze')
  }, [])

  const baseName = activeConversation?.title ?? '分析结果'

  const onDownload = useCallback(
    async (artifact: JobArtifact) => {
      try {
        await downloadArtifact(artifact.download_url, artifactFilename(artifact, baseName))
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : '下载产物失败')
      }
    },
    [baseName],
  )

  const onOpenArtifact = useCallback(async (artifact: JobArtifact) => {
    try {
      await openArtifactInTab(artifact.download_url)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '打开产物失败')
    }
  }, [])

  const onKeyDown = useCallback(
    (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
      if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
        event.preventDefault()
        void submit()
      }
    },
    [submit],
  )

  return (
    <div
      className={`cw${sideOpen ? '' : ' is-side-closed'}${panelOpen ? '' : ' is-panel-closed'}`}
    >
      {/* 窄屏下两侧是抽屉，需要一层遮罩来关闭它们；宽屏由 CSS 隐藏。 */}
      <div
        className={sideOpen || panelOpen ? 'cw-scrim is-visible' : 'cw-scrim'}
        aria-hidden="true"
        onClick={() => {
          setSideOpen(false)
          setPanelOpen(false)
        }}
      />
      <aside className="cw-side">
        <div className="cw-brand">
          <BrandMark size={26} />
          <div>
            <div className="cw-brand__name">灵眸智课</div>
            <div className="cw-brand__sub">EvidenceClass Agent</div>
          </div>
        </div>
        <div className="cw-side__body">
          <button type="button" className="cw-new" onClick={startFresh}>
            <span>＋</span> 新建对话
          </button>

          <div className="cw-side__label">会话</div>
          {conversations.length === 0 ? (
            <p className="cw-side__empty">
              还没有会话。附上素材、写下你的提示词，执行后会在这里生成一条会话。
            </p>
          ) : (
            conversations.map(item => (
              <button
                key={item.conversation_id}
                type="button"
                className={`cw-conv${item.conversation_id === activeId ? ' is-active' : ''}`}
                onClick={() => void openConversation(item)}
                title={item.title}
              >
                <span className="cw-conv__title">{item.title || '未命名会话'}</span>
                <span className="cw-conv__meta">
                  {/* 「已绑定任务 · 可追问」八条一模一样，扫读时等于没有信息。
                      改成具体任务号，至少能把会话和某次运行对上。 */}
                  {item.job_id ? `任务 ${item.job_id.slice(0, 8)}` : '仅对话'}
                </span>
              </button>
            ))
          )}
        </div>
        {/* 左侧栏底部固定几个出口：对话页是独立布局，用户不该只能靠浏览器后退离开。 */}
        <div className="cw-side__foot">
          <a className="cw-side__link" href="/new">
            表单式新建
          </a>
          <a className="cw-side__link" href="/jobs">
            任务中心
          </a>
          <a className="cw-side__link" href="/">
            返回首页
          </a>
        </div>
      </aside>

      <section className="cw-main">
        <header className="cw-head">
          {/* 对话页不套 AppShell（避免双栏），所以这里必须自带出口：
              之前只有一个侧栏开关，进了对话就没有任何按钮能回到「选表单还是对话」的首页。 */}
          <a className="cw-home" href="/" aria-label="返回首页（选择表单或对话）">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <path
                d="M14.5 5.5 8 12l6.5 6.5"
                stroke="currentColor"
                strokeWidth="1.6"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
            <span>首页</span>
          </a>
          <button
            type="button"
            className={`cw-icon-btn${sideOpen ? ' is-on' : ''}`}
            onClick={() => togglePanel('side')}
            aria-pressed={sideOpen}
            aria-label={sideOpen ? '隐藏会话列表' : '显示会话列表'}
            title={sideOpen ? '隐藏会话列表' : '显示会话列表'}
          >
            <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
              <rect
                x="1.7"
                y="2.7"
                width="12.6"
                height="10.6"
                rx="2.4"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.35"
              />
              <path d="M6.1 2.9v10.2" stroke="currentColor" strokeWidth="1.35" />
            </svg>
          </button>
          <h1 className="cw-head__title">
            {activeConversation?.title ?? (attachments.length > 0 ? attachments[0].name : '新对话')}
          </h1>
          <div className="cw-head__spacer" />
          <span className="cw-tag">证据优先</span>
          <span className="cw-tag cw-tag--quiet">
            {jobId ? '仅基于当前任务证据' : '未绑定任务'}
          </span>
          <button
            type="button"
            className={`cw-icon-btn${panelOpen ? ' is-on' : ''}`}
            onClick={() => togglePanel('panel')}
            aria-pressed={panelOpen}
            aria-label={panelOpen ? '隐藏证据与产物栏' : '显示证据与产物栏'}
            title={panelOpen ? '隐藏证据/产物栏' : '显示证据/产物栏'}
          >
            <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
              <rect
                x="1.7"
                y="2.7"
                width="12.6"
                height="10.6"
                rx="2.4"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.35"
              />
              <path d="M9.9 2.9v10.2" stroke="currentColor" strokeWidth="1.35" />
            </svg>
          </button>
        </header>

        <div className="cw-thread" ref={threadRef}>
          <div className="cw-col">
            {blocks.length === 0 ? (
              <div className="cw-empty">
                <div className="cw-empty__mark">
              <BrandMark size={44} />
            </div>
                <h2>告诉我你要做什么</h2>
                <p>
                  先选择一项能力，附上素材（可选），再用你自己的话写清楚要什么。
                  只有你按下发送，才会真正开始执行。
                </p>
                <div className="cw-skillgrid">
                  {SKILLS.map(item => (
                    <button
                      key={item.id}
                      type="button"
                      className="cw-skillcard"
                      onClick={() => {
                        setSkill(item.id)
                        if (item.needsFile) fileInputRef.current?.click()
                        textareaRef.current?.focus()
                      }}
                    >
                      <b>{item.name}</b>
                      <span>{item.description}</span>
                    </button>
                  ))}
                  <button
                    type="button"
                    className="cw-skillcard"
                    onClick={() => {
                      setSkill('analyze')
                      fileInputRef.current?.click()
                    }}
                  >
                    <b>先附素材</b>
                    <span>图片或视频；附上之后写提示词，再决定是否执行</span>
                  </button>
                </div>
              </div>
            ) : null}

            {blocks.map(block => {
              if (block.kind === 'user') {
                return (
                  <div key={block.id} className="cw-msg cw-msg--user">
                    <div className="cw-msg__body">{block.text}</div>
                  </div>
                )
              }
              if (block.kind === 'trace') {
                // 哪些角色真的参与了这次运行，只由后端发来的节点事件决定。
                // 前端不按节点名推算——那等于在这里重新实现一遍后端的角色表。
                const roleSteps = block.steps.filter(step => step.role)
                const activeRole = block.running
                  ? roleSteps[roleSteps.length - 1]?.role
                  : undefined
                const seenRoles = new Set(roleSteps.map(step => step.role))
                return (
                  <div key={block.id} className="cw-msg">
                    <div className="cw-msg__avatar">AI</div>
                    <div className="cw-msg__body" style={{ flex: 1 }}>
                      <div className="cw-trace">
                        <div className="cw-trace__head">
                          <span>执行过程</span>
                          <span className="cw-trace__pct">
                            {block.running
                              ? block.progress !== null
                                ? `${block.progress}%`
                                : '执行中'
                              : '已结束'}
                          </span>
                        </div>
                        <div className="cw-roles">
                          {ROLE_VIEW.map(item => {
                            const active = activeRole === item.id
                            const seen = seenRoles.has(item.id)
                            const state = active ? '进行中' : seen ? '已完成' : block.running ? '待命' : '未参与'
                            return (
                              <div
                                key={item.id}
                                className={`cw-role is-${active ? 'active' : seen ? 'done' : 'idle'}`}
                                title={item.hint}
                              >
                                <span className="cw-role__dot" />
                                <span className="cw-role__name">{item.name}</span>
                                <span className="cw-role__state">{state}</span>
                              </div>
                            )
                          })}
                        </div>
                        <ul className="cw-trace__list">
                          {block.steps.map(step => (
                            <li key={step.key} className={`cw-step is-${step.state}`}>
                              <span className="cw-step__dot" />
                              <span>
                                {step.label}
                                {step.role ? (
                                  <em className="cw-step__role">{ROLE_NAME[step.role]}</em>
                                ) : null}
                                {step.detail ? <small>{step.detail}</small> : null}
                              </span>
                            </li>
                          ))}
                        </ul>
                      </div>
                    </div>
                  </div>
                )
              }
              if (block.kind === 'result') {
                return (
                  <div key={block.id} className="cw-msg">
                    <div className="cw-msg__avatar">AI</div>
                    <div className="cw-msg__body" style={{ flex: 1 }}>
                      <ResultCard
                        loading={block.loading}
                        summary={block.summary}
                        error={block.error}
                        onDownload={onDownload}
                        onOpen={onOpenArtifact}
                      />
                    </div>
                  </div>
                )
              }
              return (
                <div key={block.id} className="cw-msg">
                  <div className="cw-msg__avatar">AI</div>
                  <div className="cw-msg__body">
                    <div className="cw-prose">{block.message.content}</div>
                    {block.message.citations?.length ? (
                      <div className="cw-cites">
                        {block.message.citations.map((citation, index) => (
                          <span
                            key={`${block.id}-${index}`}
                            className="cw-cite"
                            title={citation.fact ?? citation.source_ref ?? ''}
                          >
                            <span className="cw-cite__dot" />
                            <span className="cw-cite__id">
                              {citation.evidence_id ?? citation.citation_id ?? '引用'}
                            </span>
                            {citation.fact ? (
                              <span className="cw-cite__fact">{citation.fact}</span>
                            ) : null}
                          </span>
                        ))}
                      </div>
                    ) : null}
                    {block.message.limitations?.length ? (
                      <ul className="cw-limits">
                        {block.message.limitations.map(item => (
                          <li key={item}>{item}</li>
                        ))}
                      </ul>
                    ) : null}
                  </div>
                </div>
              )
            })}

            {error ? <p className="cw-alert">{error}</p> : null}
          </div>
        </div>

        <div className="cw-composer">
          <div className="cw-col">
            {attachments.length > 0 ? (
              <div className="cw-attachments">
                {attachments.map((file, index) => (
                  <span key={`${file.name}-${index}`} className="cw-attach">
                    <span className="cw-attach__name">{file.name}</span>
                    <button
                      type="button"
                      className="cw-attach__remove"
                      onClick={() =>
                        setAttachments(previous => previous.filter((_, i) => i !== index))
                      }
                      title="移除"
                    >
                      ✕
                    </button>
                  </span>
                ))}
              </div>
            ) : null}

            <div className="cw-box">
              <textarea
                ref={textareaRef}
                value={draft}
                rows={1}
                aria-label="输入你想让智能体完成的任务"
                placeholder={
                  skill === 'analyze'
                    ? '写下你想让智能体做什么，例如：识别这幅画面里的课堂行为，并指出不能得出的结论'
                    : '基于当前任务的证据提问，例如：哪些结论是没有证据支撑的？'
                }
                onChange={event => setDraft(event.target.value)}
                onKeyDown={onKeyDown}
              />
              <div className="cw-toolbar">
                <button
                  type="button"
                  className="cw-tool"
                  onClick={() => fileInputRef.current?.click()}
                  disabled={busy}
                  title="附上素材"
                >
                  📎 附件
                </button>
                {SKILLS.map(item => (
                  <button
                    key={item.id}
                    type="button"
                    className={`cw-tool${skill === item.id ? ' is-on' : ''}`}
                    onClick={() => setSkill(item.id)}
                    disabled={busy}
                    title={item.description}
                  >
                    {item.name}
                  </button>
                ))}
                <div className="cw-toolbar__spacer" />
                <button
                  type="button"
                  className="cw-send"
                  onClick={() => void submit()}
                  disabled={!canSend}
                >
                  {busy ? '执行中…' : skill === 'analyze' ? '开始分析' : '发送'}
                </button>
              </div>
            </div>
            <p className="cw-foot">
              上传不会自动执行；你按下「{skill === 'analyze' ? '开始分析' : '发送'}」才会开始。
              回答只使用当前任务的证据，没有证据时会明确说无法判断。
            </p>
          </div>
        </div>

        <input
          ref={fileInputRef}
          type="file"
          accept="image/*,video/*,audio/*"
          multiple
          hidden
          aria-label="选择课堂素材（图片、视频或音频）"
          onChange={onPickFiles}
        />
      </section>

      <aside className="cw-evidence">
        <div className="cw-evidence__head">
          <div className="cw-tabs" role="tablist">
            <button
              type="button"
              role="tab"
              aria-selected={panelTab === 'evidence'}
              className={`cw-tab${panelTab === 'evidence' ? ' is-on' : ''}`}
              onClick={() => setPanelTab('evidence')}
            >
              证据<span className="cw-tab__count">{citations.length}</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={panelTab === 'artifacts'}
              className={`cw-tab${panelTab === 'artifacts' ? ' is-on' : ''}`}
              onClick={() => setPanelTab('artifacts')}
            >
              产物<span className="cw-tab__count">{artifacts.length}</span>
            </button>
          </div>
          {/* 这里原先在空态时把同一句话写了两遍（副标题「还没有回答引用证据」+
              正文「还没有回答引用证据。完成一次分析后…」）。副标题只说明这一栏是什么，
              空态说明为什么为空。 */}
          <p className="cw-evidence__sub">
            {panelTab === 'evidence'
              ? citations.length > 0
                ? '回答里真实引用的证据'
                : '等待回答产生引用'
              : artifacts.length > 0
                ? '本次运行发布的可下载文件'
                : '等待运行产出文件'}
          </p>
        </div>

        {panelTab === 'evidence' ? (
          <div className="cw-evidence__list">
            {citations.length === 0 ? (
              <p className="cw-evidence__empty">
                先提一个问题。回答产生引用后，每条结论的证据编号与原句会列在这里，
                方便逐条核对。
              </p>
            ) : (
              citations.map((citation, index) => (
                <article key={citation.evidence_id ?? index} className="cw-ev">
                  <div className="cw-ev__id">
                    <span className="cw-cite__dot" />
                    {citation.evidence_id ?? citation.citation_id ?? `引用 ${index + 1}`}
                  </div>
                  {citation.fact ? <p className="cw-ev__fact">{citation.fact}</p> : null}
                  {citation.limitations?.length ? (
                    <p className="cw-ev__limit">边界：{citation.limitations.join('；')}</p>
                  ) : null}
                </article>
              ))
            )}
          </div>
        ) : (
          <div className="cw-evidence__list">
            {artifacts.length === 0 ? (
              <p className="cw-evidence__empty">
                还没有产物。分析成功后会发布五个文件：仪表盘、报告、证据清单、行动建议、
                原始结果。校验门拦截时不会发布任何产物。
              </p>
            ) : (
              artifacts.map(artifact => {
                const meta = ARTIFACT_META[artifact.kind]
                const previewable = artifact.kind === 'dashboard' || artifact.kind === 'report'
                return (
                  <article key={artifact.artifact_id} className="cw-art">
                    <div className="cw-art__head">
                      <span className="cw-art__label">{meta?.label ?? artifact.kind}</span>
                      <span className="cw-art__size">{formatBytes(artifact.size_bytes)}</span>
                    </div>
                    <p className="cw-art__desc">
                      {meta?.description ?? `${artifact.mime} · 未登记的产物类型`}
                    </p>
                    <div className="cw-art__actions">
                      <button
                        type="button"
                        className="cw-art__btn cw-art__btn--primary"
                        onClick={() => void onDownload(artifact)}
                      >
                        下载
                      </button>
                      {previewable ? (
                        <button
                          type="button"
                          className="cw-art__btn"
                          onClick={() => void onOpenArtifact(artifact)}
                        >
                          打开
                        </button>
                      ) : null}
                    </div>
                  </article>
                )
              })
            )}
          </div>
        )}
      </aside>
    </div>
  )
}

/**
 * 结果卡：把「跑完了」变成「能拿到什么」。
 *
 * 三条设计约束：
 * 1. 指标为空显示「暂无数据」而不是 0——分母缺失时系统拒绝计算，这是设计而非故障；
 * 2. 产物按钮一律走 blob 下载，不使用 `<a href>`（同源端点要鉴权头，跳转带不上）；
 * 3. 校验门拦截时明确写「结论不可作为最终结论」，但产物照常可下载供人工复核。
 */
function ResultCard({
  loading,
  summary,
  error,
  onDownload,
  onOpen,
}: {
  loading: boolean
  summary: ResultSummary | null
  error: string | null
  onDownload: (artifact: JobArtifact) => void
  onOpen: (artifact: JobArtifact) => void
}) {
  if (loading) {
    return (
      <div className="cw-result">
        <div className="cw-result__head">
          <span className="cw-result__title">分析结果</span>
          <span className="cw-result__pill is-idle">读取产物…</span>
        </div>
      </div>
    )
  }

  if (error) {
    return (
      <div className="cw-result">
        <div className="cw-result__head">
          <span className="cw-result__title">分析结果</span>
          <span className="cw-result__pill is-danger">读取失败</span>
        </div>
        <p className="cw-alert">{error}</p>
      </div>
    )
  }

  if (!summary) return null

  const measured = METRIC_VIEW.filter(item => summary.metrics[item.key] != null)
  const modeLabel =
    summary.mode === 'image' ? '单帧图片' : summary.mode === 'video' ? '视频' : summary.mode ?? '—'
  const pillClass =
    summary.status === 'succeeded'
      ? 'is-ok'
      : summary.status === 'failed'
        ? 'is-danger'
        : 'is-warn'
  const note = summary.metricsError
    ? `结果文件读取失败（${summary.metricsError}）。产物清单仍有效，可逐个下载核对；本地模式下产物存在内存中，服务重启后会丢失内容。`
    : summary.status === 'blocked' || summary.status === 'review'
      ? '模型给出的结论未通过校验门，已转人工复核，不能作为最终结论引用；产物仍可下载核对。'
      : measured.length === 0
        ? '指标为空不等于 0：缺少分母（如可见人数）时系统拒绝计算，而不是填 0。'
        : null
  const dashboard = summary.artifacts.find(item => item.kind === 'dashboard')

  return (
    <div className="cw-result">
      <div className="cw-result__head">
        <span className="cw-result__title">分析结果</span>
        <span className={`cw-result__pill ${pillClass}`}>
          {RESULT_STATUS_TEXT[summary.status]}
        </span>
      </div>

      <div className="cw-result__meta">
        <span>{modeLabel}</span>
        <span className="cw-result__sep" />
        <span>证据 {summary.metricsError ? '—' : `${summary.evidenceCount} 条`}</span>
        <span className="cw-result__sep" />
        <span>建议 {summary.metricsError ? '—' : `${summary.actionCount} 条`}</span>
        {summary.overall != null ? (
          <>
            <span className="cw-result__sep" />
            <span>综合分 {formatMetricValue(summary.overall)}</span>
          </>
        ) : null}
        <span className="cw-result__sep" />
        <span>产物 {summary.artifacts.length} 件</span>
      </div>

      <div className="cw-metrics">
        {METRIC_VIEW.map(item => {
          const value = summary.metrics[item.key]
          const empty = value === null || value === undefined
          const width = value === null || value === undefined ? 0 : Math.max(0, Math.min(100, value))
          return (
            <div key={item.key} className={`cw-metric${empty ? ' is-empty' : ''}`}>
              <div className="cw-metric__top">
                <span className="cw-metric__label">{item.label}</span>
                <span className="cw-metric__value">{formatMetricValue(value)}</span>
              </div>
              <div className="cw-metric__track">
                <div className="cw-metric__fill" style={{ width: `${width}%` }} />
              </div>
            </div>
          )
        })}
      </div>

      {summary.artifacts.length > 0 ? (
        <div className="cw-result__files">
          {summary.artifacts.map(artifact => {
            const meta = ARTIFACT_META[artifact.kind]
            const previewable = artifact.kind === 'dashboard' || artifact.kind === 'report'
            return (
              <div key={artifact.artifact_id} className="cw-file">
                <span className="cw-file__name">{meta?.label ?? artifact.kind}</span>
                <span className="cw-file__size">{formatBytes(artifact.size_bytes)}</span>
                <button
                  type="button"
                  className="cw-file__btn"
                  onClick={() => void onDownload(artifact)}
                >
                  下载
                </button>
                {previewable ? (
                  <button
                    type="button"
                    className="cw-file__btn"
                    onClick={() => void onOpen(artifact)}
                  >
                    打开
                  </button>
                ) : null}
              </div>
            )
          })}
        </div>
      ) : null}

      <div className="cw-result__foot">
        {note ? <span className="cw-result__note">{note}</span> : null}
        {dashboard ? (
          <button type="button" className="cw-result__cta" onClick={() => void onOpen(dashboard)}>
            打开仪表盘
          </button>
        ) : null}
      </div>
    </div>
  )
}

export default ChatPage
