import React from 'react'
import { useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { cancelJob, listJobs, retryJob } from '../../api/client'
import type { Job, JobStatus } from '../../types'
import {
  EmptyState,
  ErrorState,
  LoadingState,
  Metric,
  PageHeader,
  StatusBadge,
} from '../../components'
import {
  IconCheckCircle,
  IconImage,
  IconLayers,
  IconMore,
  IconNew,
  IconRun,
  IconVideo,
  IconX,
} from '../../components/icons'
import { useToast } from '../../components/Toast'
import {
  formatDateTime,
  isLiveStatus,
  modeText,
  relativeTime,
  statusText,
  workspacePath,
} from '../../lib/constants'

const FILTERS = [
  'ALL',
  'RUNNING',
  'NEEDS_REVIEW',
  'SUCCEEDED',
  'FAILED',
  'CANCELLED',
] as const

/** 首屏显示多少条；其余折叠，避免一屏塞满、也避免分页器在没有数据时出现。 */
const PAGE_SIZE = 8

function ModeIcon({ mode }: { mode: Job['mode'] }) {
  if (mode === 'VIDEO') return <IconVideo size={15} />
  if (mode === 'IMAGE') return <IconImage size={15} />
  return <IconLayers size={15} />
}

/**
 * 进度单元格。
 *
 * 失败/取消的任务不该显示 100%——那会让人以为「跑完了但结果是失败」，
 * 实际是中途停下的。这里对终态给出文字，只有真正在跑的任务才画进度条。
 */
function ProgressCell({ job }: { job: Job }) {
  if (job.status === 'FAILED' || job.status === 'CANCELLED') {
    return <span className="muted">{job.status === 'FAILED' ? '中断' : '已停止'}</span>
  }
  if (job.status === 'QUEUED') return <span className="muted">排队中</span>
  return (
    <div className="progress-cell">
      <div className="progress-track">
        <span style={{ width: `${Math.min(100, Math.max(0, job.progress))}%` }} />
      </div>
      <small>{job.progress}%</small>
    </div>
  )
}

export function JobsPage() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const toast = useToast()
  const jobsQuery = useQuery({ queryKey: ['jobs'], queryFn: listJobs })
  const [filter, setFilter] = React.useState<(typeof FILTERS)[number]>('ALL')
  const [expanded, setExpanded] = React.useState(false)
  const [menuJob, setMenuJob] = React.useState<string | null>(null)
  const [actionError, setActionError] = React.useState('')

  const all = jobsQuery.data ?? []
  const jobs = all.filter(job => filter === 'ALL' || job.status === filter)
  const visible = expanded ? jobs : jobs.slice(0, PAGE_SIZE)

  // 统计卡全部由真实数据算出。原来第四张卡写死「证据覆盖率 91%」——
  // 界面上摆一个无从验证的数字，比没有这张卡更糟。
  const counts = React.useMemo(() => {
    const by = (status: JobStatus) => all.filter(job => job.status === status).length
    return {
      total: all.length,
      running: by('RUNNING') + by('QUEUED'),
      review: by('NEEDS_REVIEW'),
      failed: by('FAILED'),
      withEvidence: all.filter(job => job.evidenceCount > 0).length,
      evidenceRows: all.reduce((sum, job) => sum + job.evidenceCount, 0),
    }
  }, [all])

  React.useEffect(() => {
    if (!menuJob) return
    const close = () => setMenuJob(null)
    window.addEventListener('click', close)
    return () => window.removeEventListener('click', close)
  }, [menuJob])

  const runAction = async (job: Job, action: 'cancel' | 'retry') => {
    setActionError('')
    setMenuJob(null)
    try {
      if (action === 'cancel') {
        await cancelJob(job.id)
        toast.notify('任务已取消', 'success')
      } else {
        await retryJob(job.id)
        toast.notify('任务已重新提交', 'success')
      }
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['jobs'] }),
        queryClient.invalidateQueries({ queryKey: ['run', job.id] }),
      ])
    } catch (error) {
      setActionError(error instanceof Error ? error.message : '操作失败')
      toast.notify(`操作失败：${error instanceof Error ? error.message : '未知错误'}`, 'danger')
    }
  }

  const open = (job: Job) => navigate(workspacePath(job.id, 'run'))

  const actions = (job: Job) => (
    <>
      <button
        className="row-menu"
        aria-label={`打开「${job.title}」操作菜单`}
        aria-expanded={menuJob === job.id}
        onClick={event => {
          event.stopPropagation()
          setMenuJob(menuJob === job.id ? null : job.id)
        }}
      >
        <IconMore size={16} />
      </button>
      {menuJob === job.id && (
        <div className="row-popover" onClick={event => event.stopPropagation()}>
          <button onClick={() => open(job)}>打开详情</button>
          {isLiveStatus(job.status) || job.status === 'NEEDS_REVIEW' ? (
            <button onClick={() => runAction(job, 'cancel')}>取消任务</button>
          ) : null}
          {job.status === 'FAILED' && <button onClick={() => runAction(job, 'retry')}>重试任务</button>}
        </div>
      )}
    </>
  )

  return (
    <div className="page">
      <PageHeader
        eyebrow="工作台"
        title="任务中心"
        description="管理课堂分析任务，追踪每一次智能体执行与证据产物。"
        action={
          <button className="primary-button" onClick={() => navigate('/new')}>
            <IconNew size={16} />
            新建分析
          </button>
        }
      />

      <div className="metric-grid">
        <Metric
          label="全部任务"
          value={jobsQuery.data ? counts.total : '—'}
          hint={
            jobsQuery.data
              ? `${all.filter(j => j.mode === 'VIDEO').length} 个视频 · ${all.filter(j => j.mode === 'IMAGE').length} 张单图`
              : '正在读取…'
          }
          icon={<IconRun size={17} />}
        />
        <Metric
          label="进行中"
          value={jobsQuery.data ? counts.running : '—'}
          hint={counts.running ? '正在执行或排队' : '当前没有排队任务'}
          icon={<IconRun size={17} />}
          tone="blue"
        />
        <Metric
          label="待复核"
          value={jobsQuery.data ? counts.review : '—'}
          hint={counts.review ? '需要人工确认后才能发布' : '没有待处理复核'}
          icon={<IconCheckCircle size={17} />}
          tone="amber"
        />
        <Metric
          label="已产出证据"
          value={jobsQuery.data ? counts.evidenceRows : '—'}
          hint={
            jobsQuery.data
              ? `${counts.withEvidence} 个任务带证据 · ${counts.failed} 个失败`
              : '正在读取…'
          }
          icon={<IconLayers size={17} />}
          tone="green"
        />
      </div>

      <section className="panel">
        <div className="panel-toolbar">
          <div className="tabs" role="tablist" aria-label="按状态筛选">
            {FILTERS.map(value => (
              <button
                key={value}
                role="tab"
                aria-selected={filter === value}
                className={filter === value ? 'tab active' : 'tab'}
                onClick={() => {
                  setFilter(value)
                  setExpanded(false)
                }}
              >
                {value === 'ALL' ? '全部' : statusText[value as JobStatus]}
              </button>
            ))}
          </div>
          {/* 没有筛选时不显示「清除筛选」：一个点了没有任何效果的按钮，
              只会让人怀疑筛选其实没生效。 */}
          {filter !== 'ALL' && (
            <button className="secondary-button" onClick={() => setFilter('ALL')}>
              清除筛选
              <IconX size={14} />
            </button>
          )}
        </div>

        {actionError && (
          <div className="form-error" role="alert" style={{ margin: 'var(--space-4) var(--space-5) 0' }}>
            {actionError}
          </div>
        )}

        {jobsQuery.isLoading && <LoadingState label="正在加载任务…" />}
        {jobsQuery.isError && <ErrorState onRetry={() => jobsQuery.refetch()} />}
        {!jobsQuery.isLoading && !jobsQuery.isError && jobs.length === 0 && (
          <EmptyState
            message={filter === 'ALL' ? '还没有任务。' : `没有「${statusText[filter as JobStatus]}」状态的任务。`}
            onCreate={filter === 'ALL' ? () => navigate('/new') : undefined}
          />
        )}

        {!jobsQuery.isLoading && !jobsQuery.isError && jobs.length > 0 && (
          <>
            <div className="table-wrap job-table">
              <table>
                <thead>
                  <tr>
                    <th>任务</th>
                    <th>模式</th>
                    <th>状态</th>
                    <th>进度</th>
                    <th>创建时间</th>
                    <th className="numeric">证据</th>
                    <th aria-label="操作" />
                  </tr>
                </thead>
                <tbody>
                  {visible.map(job => (
                    <tr key={job.id}>
                      <td>
                        <button className="table-link" onClick={() => open(job)}>
                          <span className="job-mode-icon">
                            <ModeIcon mode={job.mode} />
                          </span>
                          <span>
                            <b>{job.title}</b>
                            <small className="mono">{job.id.slice(0, 8)}</small>
                          </span>
                        </button>
                      </td>
                      <td>
                        <span className="mode-pill">{modeText[job.mode]}</span>
                      </td>
                      <td>
                        <StatusBadge status={job.status} />
                        {/* 界面上展示中文原因，原始错误码退到 title：
                            直接印 UNCLASSIFIED_INFRASTRUCTURE_ERROR 等于把枚举丢给用户。 */}
                        {job.error && (
                          <small
                            className="error-code"
                            title={job.failure?.hint ?? job.error}
                          >
                            {shortFailure(job)}
                          </small>
                        )}
                      </td>
                      <td>
                        <ProgressCell job={job} />
                      </td>
                      <td className="muted">{formatDateTime(job.createdAt)}</td>
                      <td className="numeric muted">
                        {job.evidenceCount > 0 ? `${job.evidenceCount} 条` : '—'}
                      </td>
                      <td className="row-action-cell">{actions(job)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {/* 窄屏不用表格：六列挤进 390px 只会被裁掉，改成卡片后每条任务
                都能完整看到状态、进度与证据数。 */}
            <ul className="job-cards">
              {visible.map(job => (
                <li key={job.id} className="job-card">
                  <button className="job-card-main" onClick={() => open(job)}>
                    <span className="job-mode-icon">
                      <ModeIcon mode={job.mode} />
                    </span>
                    <span className="job-card-body">
                      <b>{job.title}</b>
                      <small>
                        {modeText[job.mode]} · {formatDateTime(job.createdAt)} ·{' '}
                        {job.evidenceCount > 0 ? `${job.evidenceCount} 条证据` : '暂无证据'}
                      </small>
                    </span>
                    <StatusBadge status={job.status} />
                  </button>
                  <div className="job-card-foot">
                    <ProgressCell job={job} />
                    <span className="muted">更新于 {relativeTime(job.createdAt)}</span>
                  </div>
                </li>
              ))}
            </ul>

            {jobs.length > PAGE_SIZE && (
              <div className="list-more">
                <button className="secondary-button" onClick={() => setExpanded(value => !value)}>
                  {expanded ? '收起' : `展开全部 ${jobs.length} 条`}
                </button>
              </div>
            )}
          </>
        )}
      </section>
    </div>
  )
}

/** 失败原因的人类可读版本：优先后端给的 hint，其次去掉前缀的错误码。 */
function shortFailure(job: Job): string {
  const hint = job.failure?.hint?.trim()
  if (hint) return hint.length > 14 ? hint.slice(0, 14) + '…' : hint
  const code = job.failure?.code ?? job.error ?? ''
  return code.replace(/_/g, ' ').toLowerCase()
}
