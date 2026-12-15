import type { ComponentType } from 'react'
import {
  IconEvaluation,
  IconKnowledge,
  IconSettings,
  type IconProps,
} from '../components/icons'
import type { AnalysisMode, JobStatus } from '../types'

export const statusText: Record<JobStatus, string> = {
  // 后端建完任务先落 CREATED，前端缺这一项时徽标会直接把英文枚举印出来。
  CREATED: '待上传',
  UPLOADING: '上传中',
  QUEUED: '排队中',
  RUNNING: '运行中',
  NEEDS_REVIEW: '待复核',
  SUCCEEDED: '成功',
  FAILED: '失败',
  CANCELLED: '已取消',
}

export const modeText: Record<AnalysisMode, string> = {
  IMAGE: '单图',
  VIDEO: '短视频',
  STRUCTURED: '结构化',
}

/** 状态 → 任务列表左侧状态点的视觉色调。 */
export type StatusTone = 'running' | 'review' | 'done' | 'failed' | 'idle'

export const statusTone: Record<JobStatus, StatusTone> = {
  CREATED: 'idle',
  UPLOADING: 'running',
  QUEUED: 'idle',
  RUNNING: 'running',
  NEEDS_REVIEW: 'review',
  SUCCEEDED: 'done',
  FAILED: 'failed',
  CANCELLED: 'idle',
}

/** 进行中的状态需要轮询与实时订阅。允许 undefined，便于调用方直接传可选状态。 */
export const isLiveStatus = (status?: JobStatus) =>
  status === 'CREATED' ||
  status === 'UPLOADING' ||
  status === 'QUEUED' ||
  status === 'RUNNING'

/**
 * 轮询间隔（毫秒）。
 *
 * 集中在这里是为了让「谁在多久问一次后端」一眼可查：各处散落魔数时，
 * 一个任务会被好几个视图以不同节奏重复拉取，日志看起来像在空转。
 */
export const POLL_INTERVAL = {
  /** 当前任务：状态与步骤，最需要及时。 */
  activeJob: 5_000,
  /** 侧栏任务列表：只是给一行状态文字用，慢一拍也无妨。 */
  jobList: 10_000,
} as const

/**
 * 轮询是否应当继续。
 *
 * 标签页在后台时继续按秒级打后端，用户看不到、服务端却要一直算——日志里
 * 「一直重复」的一大半来自这里。切回前台时 React Query 会立即补一次，
 * 所以数据不会停在旧值上。
 */
export function shouldPoll(interval: number): number | false {
  if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
    return false
  }
  return interval
}

/** 侧栏底部工具区：不依赖具体任务的管理入口。 */
export type ToolItem = {
  to: string
  label: string
  icon: ComponentType<IconProps>
}

export const toolItems: readonly ToolItem[] = [
  { to: '/knowledge', label: '知识库', icon: IconKnowledge },
  { to: '/evaluation', label: '评测中心', icon: IconEvaluation },
  { to: '/settings', label: '设置与模型能力', icon: IconSettings },
]

/** 任务工作台的页签。key 同时是路由片段。 */
export type WorkspaceTab = {
  key: string
  label: string
  hint: string
}

export const workspaceTabs: readonly WorkspaceTab[] = [
  { key: 'run', label: '运行轨迹', hint: '计划、工具调用与检查点' },
  { key: 'evidence', label: '证据', hint: '逐条可回溯的画面与语音证据' },
  { key: 'reviews', label: '复核', hint: '需要人工确认的结论' },
  { key: 'results', label: '报告与问答', hint: '指标、报告文件与限定问答' },
]

export const DEFAULT_TAB = 'run'

/** 任务工作台地址。证据页与结果页通过 job_id 查询参数取任务，因此一并带上。 */
export function workspacePath(jobId: string, tab: string = DEFAULT_TAB): string {
  const id = encodeURIComponent(jobId)
  return `/t/${id}/${tab}?job_id=${id}`
}

/**
 * 绝对时间：「11/13 11:50」，跨年时补上年份。
 *
 * 时间格式化只允许发生在渲染处。之前数据层先把时间格式化成字符串，侧栏再拿它
 * 去 `Date.parse` 算相对时间，V8 会把「11/13 11:50」解析成 **2001 年**，
 * 于是侧栏每一条任务都显示 2001/11/13。
 */
export function formatDateTime(input?: string): string {
  if (!input) return '—'
  const t = Date.parse(input)
  if (Number.isNaN(t)) return input
  const date = new Date(t)
  const pad = (n: number) => String(n).padStart(2, '0')
  const sameYear = date.getFullYear() === new Date().getFullYear()
  const md = `${pad(date.getMonth() + 1)}/${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
  return sameYear ? md : `${date.getFullYear()}/${md}`
}

/** 列表里显示相对时间，比绝对时间戳更好扫读。 */
export function relativeTime(input?: string): string {
  if (!input) return ''
  const t = Date.parse(input)
  // 解析不了就原样显示，绝不留下一个空的"成功 ·"。
  if (Number.isNaN(t)) return input
  const diff = Date.now() - t
  if (diff < 0) return formatDateTime(input)
  const minutes = Math.floor(diff / 60_000)
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟前`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} 小时前`
  const days = Math.floor(hours / 24)
  if (days < 7) return `${days} 天前`
  return formatDateTime(input)
}

/** 长哈希只显示前 8 位：界面上没人会去读 64 个十六进制字符。 */
export function shortHash(value?: string): string {
  if (!value) return ''
  return value.length > 8 ? `${value.slice(0, 8)}…` : value
}

/** UUID 太长，列表里只显示前 8 位。 */
export function shortId(id: string): string {
  return id.length > 12 ? id.slice(0, 8) : id
}
