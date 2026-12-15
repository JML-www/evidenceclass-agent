import React from 'react'
import { useLocation, useNavigate, useParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  cancelJob,
  deleteJob,
  getJobModelCalls,
  getMe,
  getModels,
  getRun,
  isMockApi,
  listJobs,
  rerunJob,
  type ModelCatalog,
} from '../../api/client'
import type { AgentRole, Job, JobFailure, JobStatus } from '../../types'
import {
  EmptyState,
  ErrorState,
  KeyValue,
  LoadingState,
  PageHeader,
  StatusBadge,
  StepRow,
} from '../../components'
import { IconInfo, IconRefresh, IconX } from '../../components/icons'
import { useToast } from '../../components/Toast'
import { AgentChain, ChainHint } from './AgentChain'
import { statusText } from '../../lib/constants'

/** 失败类别 → 中文标签，便于用户一眼看出是哪一层出的问题。 */
const CATEGORY_LABEL: Record<string, string> = {
  INPUT: '输入',
  MEDIA: '素材',
  SCHEMA: '库结构',
  DATABASE: '数据库',
  MODEL: '模型',
  BROKER: '任务队列',
  BUDGET: '预算',
  PERMISSION: '权限',
  RETRIEVAL: '知识检索',
  INTERNAL: '系统内部',
}

type Remediation = {
  /** 主按钮文案；为空表示这类失败没有可点的动作，只能照提示操作。 */
  label: string
  kind: 'rerun' | 'navigate' | 'none'
  to?: string
  /** 补充说明，解释为什么这个动作能解决问题。 */
  note: string
}

/**
 * 把后端给出的处置动作翻成界面动作。
 *
 * 关键点：**这里不猜测原因**。过去无论什么错误都提示「检查媒体格式和大小、
 * 重新运行」，于是一个数据库结构过期的失败会被当成素材问题，用户反复重传
 * 却永远失败。现在原因与动作都由后端失败目录给出，前端只负责渲染。
 */
/** 目录里的展示名；查不到就退回原始 ID，绝不猜。 */
function labelOf(catalog: ModelCatalog, id: string, capability: 'text' | 'vision'): string {
  const pool = capability === 'text' ? catalog.text_models : catalog.vision_models
  return pool.find(item => item.id === id)?.label ?? id
}

/** 该模型是否会把数据发到本机之外。查不到时按「会」处理（fail closed）。 */
function isExternalModel(
  catalog: ModelCatalog,
  id: string,
  capability: 'text' | 'vision',
): boolean {
  const pool = capability === 'text' ? catalog.text_models : catalog.vision_models
  const option = pool.find(item => item.id === id)
  return option ? option.external : true
}

function remediationFor(failure: JobFailure): Remediation {
  switch (failure.action) {
    case 'RETRY':
      return {
        label: '重新运行',
        kind: 'rerun',
        note: '重新运行会创建一条新的执行记录，历史记录不会被覆盖。',
      }
    case 'WAIT_AND_RETRY':
      return {
        label: '稍后重新运行',
        kind: 'rerun',
        note: '这是可自行恢复的问题，等待片刻后重试即可；连续重试会加重排队。',
      }
    case 'FIX_MEDIA':
      return {
        label: '重新提交素材',
        kind: 'navigate',
        to: '/new',
        note: '问题出在素材本身，需要换一份素材后重新提交分析。',
      }
    case 'FIX_INPUT':
      return {
        label: '返回新建分析',
        kind: 'navigate',
        to: '/new',
        note: '请调整提交内容后重新发起分析。',
      }
    case 'RESTART_TO_HEAL':
      return {
        label: '重启后重新运行',
        kind: 'rerun',
        note: '这是服务端结构或组件问题，与素材无关。请先重启服务（结构会自动补齐），再重新运行。',
      }
    case 'CONTACT_SUPPORT':
      return {
        label: '',
        kind: 'none',
        note: '这类问题需要结合服务端日志排查，请把本次运行 ID 与错误码一并反馈。',
      }
    default:
      return { label: '', kind: 'none', note: '' }
  }
}

/** 能力链路的中文名。枚举来自后端 model_ledger.CAPABILITIES。 */
function capabilityLabel(capability: string): string {
  switch (capability) {
    case 'vision':
      return '视觉'
    case 'asr':
      return '语音'
    case 'ocr':
      return '画面文字'
    case 'text':
      return '文本'
    default:
      return capability
  }
}

/**
 * 延迟的可读写法。
 *
 * 阈值取 1 秒：模型调用里 800 毫秒和 8 秒是完全不同的体验，把前者写成
 * 「0.8 秒」会让人以为它和「0.08 秒」差不多；后者写成「8000 毫秒」又没人读得懂。
 */
function formatLatency(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} 毫秒`
  return `${(ms / 1000).toFixed(1)} 秒`
}

export function RunPage() {
  const { jobId: routeJobId } = useParams()
  const navigate = useNavigate()
  const location = useLocation()
  const queryClient = useQueryClient()
  const toast = useToast()
  // 只读展示工作区当前生效的模型，用来替换资源摘要里原先写死的占位值。
  const modelsQuery = useQuery({ queryKey: ['models'], queryFn: getModels })
  const catalog = modelsQuery.data
  // 只有「刚提交完分析」进来的这一次才自动去结果页；直接打开历史任务不打扰。
  const fromSubmit = Boolean(
    (location.state as { fromSubmit?: boolean } | null)?.fromSubmit,
  )
  // 删除是不可逆动作：界面上只对 Owner 展示，后端另有 job:delete 权限校验。
  const meQuery = useQuery({ queryKey: ['me'], queryFn: getMe, enabled: !isMockApi })
  const isOwner = !isMockApi && meQuery.data?.role === 'OWNER'
  // 从侧边栏进入 /runs 时 URL 里没有 id：回退到最近一次任务，而不是写死一个
  // 演示 id 去打后端（那会被 422 拒绝）。
  const jobsQuery = useQuery({
    queryKey: ['jobs'],
    queryFn: listJobs,
    // 没有路由参数时才需要列表兜底；Mock 模式下同样需要这个查询。
    enabled: !routeJobId,
  })
  const jobId = routeJobId ?? jobsQuery.data?.[0]?.id
  // 轮询与实时订阅都归 TaskWorkspace 统一管理（同一个 queryKey），这里只读
  // 缓存。此前本页自己又开了 5 秒轮询 + 一条 SSE，与外壳里的订阅叠加，
  // 同一个任务每几秒被拉两遍——服务端日志因此看起来在无限重复。
  const runQuery = useQuery({
    queryKey: ['run', jobId],
    queryFn: () => getRun(jobId as string),
    enabled: Boolean(jobId),
    notifyOnChangeProps: ['data', 'isLoading', 'isError', 'isFetching', 'status'],
  })
  const data = runQuery.data
  // 本次运行真实调用过哪些模型（不是「当前配置」）。任务结束才刷新意义不大，
  // 运行中也刷：观察者一帧一帧调模型，看到次数往上走才说明链路真的在动。
  const modelCallsQuery = useQuery({
    queryKey: ['model-calls', jobId],
    queryFn: () => getJobModelCalls(jobId as string),
    enabled: Boolean(jobId) && !isMockApi,
  })
  const modelCalls = modelCallsQuery.data
  const [actionError, setActionError] = React.useState('')
  // 协作链上的筛选：点角色只看它做的步骤。
  const [roleFilter, setRoleFilter] = React.useState<AgentRole | null>(null)
  const visibleSteps = React.useMemo(() => {
    if (!data) return []
    if (!roleFilter) return data.steps
    return data.steps.filter(step => (step.role ?? 'gate') === roleFilter)
  }, [data, roleFilter])

  // 任务从「进行中」翻到终态时自动打开结果页——否则进度条走到 100% 就没有
  // 下一步了。要求真的观察到状态变化，所以直接打开一个已完成的历史任务不会触发。
  const previousStatus = React.useRef<JobStatus | null>(null)
  React.useEffect(() => {
    const current = runQuery.data?.job.status ?? null
    if (!current) return
    const before = previousStatus.current
    previousStatus.current = current
    if (!fromSubmit || !jobId || !before || before === current) return
    if (current !== 'SUCCEEDED' && current !== 'NEEDS_REVIEW') return
    toast.notify('分析已完成，正在打开结果页…', 'success')
    const timer = setTimeout(
      () => navigate(`/results?job_id=${jobId}`, { replace: true, state: null }),
      1500,
    )
    return () => clearTimeout(timer)
  }, [runQuery.data?.job.status, fromSubmit, jobId, navigate, toast])

  const action = async (kind: 'cancel' | 'rerun' | 'delete') => {
    if (!jobId) return
    setActionError('')
    try {
      if (kind === 'cancel') {
        await cancelJob(jobId)
        toast.notify('任务已取消', 'success')
      } else if (kind === 'delete') {
        await deleteJob(jobId)
        await queryClient.invalidateQueries({ queryKey: ['jobs'] })
        toast.notify('任务已删除，媒体文件会在保留期结束后自动清理', 'success')
        navigate('/jobs')
        return
      } else {
        const result = await rerunJob(jobId)
        if (result && typeof result === 'object' && 'job_id' in result) {
          await queryClient.invalidateQueries({ queryKey: ['jobs'] })
          toast.notify('已创建新的执行记录', 'success')
          navigate(`/runs/${String(result.job_id)}`)
          return
        }
      }
      await queryClient.invalidateQueries({ queryKey: ['jobs'] })
      await runQuery.refetch()
    } catch (error) {
      setActionError(error instanceof Error ? error.message : '操作失败')
      toast.notify(`操作失败：${error instanceof Error ? error.message : '未知错误'}`, 'danger')
    }
  }

  if (!jobId) {
    return (
      <div className="page">
        <PageHeader
          eyebrow="运行轨迹"
          title="执行详情"
          description="还没有可查看的执行记录"
        />
        <EmptyState message="请先在「新建分析」里提交一份课堂素材，执行记录会出现在这里。" />
      </div>
    )
  }

  return (
    <div className="page">
      <PageHeader
        eyebrow="运行轨迹"
        title={data?.job.title ?? '执行详情'}
        description={`任务 ${String(jobId).slice(0, 8)} · 结构化执行记录，不展示模型私有思维链。`}
        action={
          <div className="header-actions">
            <button
              className="secondary-button"
              disabled={!data || ['SUCCEEDED', 'FAILED', 'CANCELLED'].includes(data.job.status)}
              onClick={() => action('cancel')}
            >
              <IconX size={15} />
              取消任务
            </button>
            <button className="primary-button" onClick={() => action('rerun')}>
              <IconRefresh size={15} />
              重新运行
            </button>
            {isOwner && (
              <button
                className="secondary-button"
                disabled={!data || data.job.status === 'RUNNING'}
                onClick={() => action('delete')}
              >
                删除任务
              </button>
            )}
          </div>
        }
      />

      {actionError && (
        <div className="form-error" role="alert">
          {actionError}
        </div>
      )}

      {data && ['SUCCEEDED', 'NEEDS_REVIEW'].includes(data.job.status) && (
        <div className="result-callout" role="status">
          <div className="result-callout-text">
            <b>分析已完成，结果已生成</b>
            <p>
              指标与报告在「结果与问答」，逐条证据在「证据浏览器」，
              报告文件可在结果页直接下载。
            </p>
          </div>
          <button
            className="primary-button"
            onClick={() => navigate(`/results?job_id=${jobId}`)}
          >
            查看分析结果
          </button>
        </div>
      )}

      {runQuery.isLoading ? (
        <LoadingState label="正在载入执行时间线…" />
      ) : runQuery.isError || !data ? (
        <ErrorState onRetry={() => runQuery.refetch()} />
      ) : (
        <div className="run-grid">
          <section className="panel">
            {/* 只有真正处于失败态才给出「处置动作」。任务已重新排队/正在运行时
                仍然把上一条错误连同按钮一起显示，会让人以为还没重试而反复点击。 */}
            {data.job.error && data.job.status === 'FAILED' && (
              <div className="run-error">
                <div className="run-error-head">
                  <b>错误码：{data.job.failure?.code ?? data.job.error}</b>
                  {data.job.failure?.category && (
                    <span className="run-error-tag">
                      {CATEGORY_LABEL[data.job.failure.category] ?? data.job.failure.category}
                    </span>
                  )}
                  {data.job.failure?.stage && (
                    <span className="run-error-tag">阶段：{data.job.failure.stage}</span>
                  )}
                </div>
                {/* 原因说明由后端给出；没有结构化信息时才退回原始错误文本。 */}
                <p>{data.job.failure?.hint ?? '本次分析未能完成。'}</p>
                {(() => {
                  const remediation = remediationFor(data.job.failure ?? { code: data.job.error })
                  return (
                    <>
                      {remediation.note && (
                        <p className="run-error-note">{remediation.note}</p>
                      )}
                      {remediation.kind === 'rerun' && (
                        <button
                          className="primary-button"
                          onClick={() => action('rerun')}
                        >
                          <IconRefresh size={15} />
                          {remediation.label}
                        </button>
                      )}
                      {remediation.kind === 'navigate' && (
                        <button
                          className="primary-button"
                          onClick={() => navigate(remediation.to as string)}
                        >
                          {remediation.label}
                        </button>
                      )}
                    </>
                  )
                })()}
                {data.job.failure?.message && (
                  <details className="run-error-detail">
                    <summary>技术细节</summary>
                    <pre>{data.job.failure.message}</pre>
                  </details>
                )}
              </div>
            )}
            {data.job.error && data.job.status !== 'FAILED' && (
              <div className="run-error run-error-stale">
                <b>上次失败：{data.job.failure?.code ?? data.job.error}</b>
                <p>{data.job.failure?.hint ?? '上一次运行未能完成，本次运行进行中。'}</p>
              </div>
            )}
            {/* 自动重试是系统行为，必须让人看得见：否则任务在「排队中」停留时
                用户会以为卡住了，或者误以为需要自己再点一次。 */}
            {Boolean(data.job.attempt && data.job.attempt > 1) &&
              (data.job.status === 'QUEUED' || data.job.status === 'RUNNING') && (
                <div className="run-retry-note" role="status">
                  <b>第 {data.job.attempt} 次尝试</b>
                  <p>
                    上一次失败属于可自行恢复的问题，系统已自动重排本次尝试，无需手动操作。
                    连续失败达到上限后才会转为等待人工处理。
                  </p>
                </div>
              )}
            <div className="run-summary">
              <div>
                <StatusBadge status={data.job.status} />
                <h2>执行进度</h2>
              </div>
              <strong>{data.job.progress}%</strong>
            </div>
            <div className="big-progress">
              <span style={{ width: `${data.job.progress}%` }} />
            </div>

            {/* 三个智能体不是画在文档里的三角，而是这条链：观测者看、计算者算、
                表述者写、校验门决定能不能发。点任一角色只看它做的步骤。 */}
            <AgentChain steps={data.steps} active={roleFilter} onToggle={setRoleFilter} />
            {roleFilter && (
              <ChainHint
                role={roleFilter}
                count={data.steps.filter(step => (step.role ?? 'gate') === roleFilter).length}
                onClear={() => setRoleFilter(null)}
              />
            )}

            <div className="step-list">
              {visibleSteps.map(step => (
                <StepRow key={step.id} step={step} />
              ))}
            </div>
          </section>

          <aside className="run-side">
            <section className="panel">
              <h3 className="section-title">本次模型调用</h3>
              {/*
                这里此前显示的是「当前配置」，页脚还标了「（当前配置）」免责。
                但那回答不了「这次到底谁在跑」——换了基底模型之后，配置写着新模型、
                任务里却可能还是旧缓存，光看配置无法分辨。
                现在优先展示真实调用台账；没有记录就如实说没有记录。
              */}
              {isMockApi ? (
                <p className="muted-line">离线示例模式不会调用真实模型。</p>
              ) : modelCallsQuery.isLoading ? (
                <p className="muted-line">正在读取调用记录…</p>
              ) : modelCalls?.recorded ? (
                <>
                  <div className="model-call-list">
                    {modelCalls.entries.map(entry => (
                      <div
                        key={`${entry.provider}:${entry.model}:${entry.capability}`}
                        className="model-call-row"
                      >
                        <div className="model-call-id">
                          <b>{entry.model}</b>
                          <small>
                            {capabilityLabel(entry.capability)} · {entry.provider}
                          </small>
                        </div>
                        <div className="model-call-nums">
                          <span>{entry.calls} 次</span>
                          {entry.failed > 0 && (
                            <span className="model-call-failed">{entry.failed} 次失败</span>
                          )}
                          {entry.avgLatencyMs != null && (
                            <span>平均 {formatLatency(entry.avgLatencyMs)}</span>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                  <div className="model-call-total">
                    <span>共 {modelCalls.totalCalls} 次调用</span>
                    {modelCalls.failedCalls > 0 && (
                      <span className="model-call-failed">
                        {modelCalls.failedCalls} 次失败
                      </span>
                    )}
                    <span>
                      成本：
                      {modelCalls.cost != null
                        ? // 已知为 0 就是免费——写「$0.0000」会让人以为在暗示
                          // 「只是四舍五入到 0」，而它其实是明确的免费档。
                          modelCalls.cost === 0
                          ? '免费'
                          : `$${modelCalls.cost.toFixed(4)}`
                        : modelCalls.costKnownCalls > 0
                          ? `部分未知（${modelCalls.costKnownCalls}/${modelCalls.totalCalls} 次已知）`
                          : '未知'}
                    </span>
                  </div>
                </>
              ) : (
                <p className="muted-line">
                  本次运行没有留下调用记录。可能是任务还没走到观测阶段，或者用了不经过
                  模型网关的本地产能（例如确定性占位模型）。
                </p>
              )}

              {catalog && (
                <details className="model-config-details">
                  <summary>当前工作区配置</summary>
                  <KeyValue
                    label="视觉模型"
                    value={labelOf(catalog, catalog.vision_model, 'vision')}
                  />
                  <KeyValue
                    label="文本模型"
                    value={labelOf(catalog, catalog.chat_model, 'text')}
                  />
                  <KeyValue
                    label="数据流向"
                    value={
                      isExternalModel(catalog, catalog.vision_model, 'vision') ||
                      isExternalModel(catalog, catalog.chat_model, 'text')
                        ? '包含云端调用'
                        : '全部在本机完成'
                    }
                  />
                </details>
              )}
              <KeyValue label="执行节点" value={`${data.steps.length} 个`} />
            </section>
            <section className="panel callout">
              <span>
                <IconInfo size={16} />
              </span>
              <p>时间线只记录结构化计划、工具输入摘要和结果摘要，不暴露模型私有思维链。</p>
            </section>
          </aside>
        </div>
      )}
    </div>
  )
}
