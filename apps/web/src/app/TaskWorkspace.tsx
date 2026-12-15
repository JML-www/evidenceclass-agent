import React from 'react'
import { Link, Outlet, useLocation, useParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  getRun,
  isMockApi,
  listJobs,
  streamJobEvents,
  type JobEventStreamState,
} from '../api/client'
import type { AgentStep, Job, JobStatus } from '../types'
import { StatusBadge } from '../components'
import { IconMenu } from '../components/icons'
import {
  DEFAULT_TAB,
  POLL_INTERVAL,
  isLiveStatus,
  modeText,
  shouldPoll,
  shortId,
  statusText,
  workspacePath,
  workspaceTabs,
} from '../lib/constants'

/**
 * 任务工作台：一个任务的全部视图都在同一页里，靠页签切换。
 *
 * 这里同时是**这个任务的唯一取数入口**。过去四个页签各自开着 useQuery 与
 * 轮询定时器，加上侧栏的任务列表一起打后端，同一个任务每几秒会被拉好几遍，
 * 服务端日志看起来就像在无限重复。现在收敛成：
 *   1. 一条 ``['run', jobId]`` 查询（各页签直接复用缓存，不再自己开轮询）；
 *   2. 一条常驻 SSE 订阅，断线由 client 负责重连；
 *   3. 只有在没有实时推送可用时才按 ``POLL_INTERVAL`` 轮询兜底。
 */
export function TaskWorkspace() {
  const { jobId: rawJobId } = useParams()
  const jobId = rawJobId ? decodeURIComponent(rawJobId) : ''
  const location = useLocation()
  const queryClient = useQueryClient()

  const [streamState, setStreamState] = React.useState<JobEventStreamState | null>(null)
  // SSE 已经确认接上、并且收到过事件之后，轮询就退居二线：只在页面不可见
  // 或推送断掉时才需要它。
  const [streamAlive, setStreamAlive] = React.useState(false)

  const runQuery = useQuery({
    queryKey: ['run', jobId],
    queryFn: () => getRun(jobId),
    enabled: Boolean(jobId),
    refetchInterval: query => {
      if (isMockApi || streamAlive) return false
      return isLiveStatus(query.state.data?.job.status)
        ? shouldPoll(POLL_INTERVAL.activeJob)
        : false
    },
    refetchIntervalInBackground: false,
  })
  const job = runQuery.data?.job

  // 侧栏可能还没载入，这里兜底一次标题。
  const jobsQuery = useQuery({
    queryKey: ['jobs'],
    queryFn: listJobs,
    enabled: !runQuery.data,
    staleTime: 30_000,
  })
  const fallbackJob = jobsQuery.data?.find(item => item.id === jobId)
  const displayJob = job ?? fallbackJob

  // 实时事件：按任务建立一条持久订阅，随任务切换而重建、离开页面而释放。
  React.useEffect(() => {
    if (isMockApi || !jobId) return
    const controller = new AbortController()
    let received = false
    setStreamState('connecting')
    streamJobEvents(
      jobId,
      event => {
        received = true
        setStreamAlive(true)
        applyEvent(queryClient, jobId, event.payload)
      },
      {
        signal: controller.signal,
        onState: state => {
          setStreamState(state)
          // 断开时立刻放开轮询兜底，别让界面停在旧状态上等重连。
          if (state === 'reconnecting' || state === 'closed') {
            setStreamAlive(false)
            void runQuery.refetch()
          }
        },
        // 任务已经走到终态，事件流由服务端收尾。补取一次快照，
        // 拿到事件里没带的字段（标题、证据数等）后就不再重连。
        onDone: () => void runQuery.refetch(),
      },
    ).catch(() => undefined)
    return () => {
      controller.abort()
      // 卸载时保留 statusAlive=false，避免下一个任务误用上一条订阅的状态。
      if (received) setStreamAlive(false)
    }
    // queryClient 与 refetch 是稳定引用，不该进依赖导致重连。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId, queryClient])

  // 标签页切回前台时补一次：后台期间轮询已挂起，不能让数据停在旧值。
  React.useEffect(() => {
    if (isMockApi) return
    const onVisible = () => {
      if (document.visibilityState === 'visible') void runQuery.refetch()
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId])

  const activeTab =
    workspaceTabs.find(tab => location.pathname.endsWith(`/${tab.key}`))?.key ?? DEFAULT_TAB

  const steps = runQuery.data?.steps ?? []
  const running = steps.find(step => step.status === 'running')

  return (
    <>
      <div className="agent-context">
        <button
          className="agent-icon-button agent-menu-button"
          aria-label="切换导航"
          onClick={() => {
            // 不要直接改 DOM 类名：遮罩层是 React 渲染的，绕过状态的结果是
            // 「侧栏出来了、遮罩没出来」，点空白处也关不掉。交给外壳统一处理。
            window.dispatchEvent(new CustomEvent('evidenceclass:toggle-rail'))
          }}
        >
          <IconMenu />
        </button>

        <div className="agent-context-main">
          <div className="agent-crumbs">
            任务
            <span aria-hidden="true">›</span>
            <span>{shortId(jobId)}</span>
          </div>
          <h1>{displayJob?.title ?? '正在载入任务…'}</h1>
          <div className="agent-context-meta">
            {displayJob && <StatusBadge status={displayJob.status} />}
            {displayJob && <span>{modeText[displayJob.mode]}</span>}
            {/* 只有真正在跑时才显示百分比：终态显示 100% 会让「失败」看起来像「跑完了」。 */}
            {displayJob && isLiveStatus(displayJob.status) && (
              <span>{displayJob.progress}%</span>
            )}
            {/* 详情接口不返回证据条数（0 与「未知」无法区分），没有就不写。 */}
            {displayJob && displayJob.evidenceCount > 0 && (
              <span>{displayJob.evidenceCount} 条证据</span>
            )}
            {running && <span>当前：{running.label}</span>}
          </div>
        </div>
      </div>

      {/*
        连接状况只在「不健康」时露头。正常推送时完全没有提示，才不会让人
        误以为界面上那个小圆点是装饰。
      */}
      {streamState === 'reconnecting' && (
        <p className="agent-stream-note" role="status">
          实时推送已断开，正在重连；期间自动按 {POLL_INTERVAL.activeJob / 1000} 秒刷新。
        </p>
      )}

      <nav className="agent-tabs" aria-label="任务视图">
        {workspaceTabs.map(tab => (
          <Link
            key={tab.key}
            to={workspacePath(jobId, tab.key)}
            title={tab.hint}
            className={tab.key === activeTab ? 'agent-tab is-active' : 'agent-tab'}
            aria-current={tab.key === activeTab ? 'page' : undefined}
          >
            {tab.label}
          </Link>
        ))}
      </nav>

      <div className="agent-body">
        {isMockApi || displayJob || jobsQuery.isLoading ? (
          <Outlet />
        ) : (
          <div className="page">
            <div className="state-box empty-state">
              <p>找不到这个任务，它可能已被删除。</p>
              <Link className="secondary-button" to="/jobs">
                查看全部任务
              </Link>
            </div>
          </div>
        )}
      </div>
    </>
  )
}

/**
 * 把一条事件合进当前任务的缓存。
 *
 * 事件体是「只含变化量」的补丁，所以这里只覆盖它真正带了的字段，其余保持
 * 不变——不能整体替换，否则标题、证据数这类事件里没有的字段会被抹掉。
 */
function applyEvent(
  queryClient: ReturnType<typeof useQueryClient>,
  jobId: string,
  payload: Record<string, unknown>,
): void {
  queryClient.setQueryData(
    ['run', jobId],
    (previous: { job: Job; steps: AgentStep[] } | undefined) => {
      if (!previous) return previous
      const progress = Number(payload.progress ?? payload.job_progress ?? NaN)
      const status = String(payload.status ?? payload.job_status ?? '').toUpperCase()
      return {
        ...previous,
        job: {
          ...previous.job,
          progress: Number.isFinite(progress) ? progress : previous.job.progress,
          status: status in statusText ? (status as JobStatus) : previous.job.status,
        },
      }
    },
  )
}
