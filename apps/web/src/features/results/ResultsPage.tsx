import React from 'react'
import { useLocation, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { artifactObjectUrl, fetchArtifactBlob, isMockApi, listArtifacts, listJobs } from '../../api/client'
import {
  BarMetric,
  Citation,
  EmptyState,
  ErrorState,
  InfoBlock,
  LoadingState,
  PageHeader,
} from '../../components'
import { IconAlert, IconDownload, IconExternal } from '../../components/icons'
import { InteractiveQa } from './InteractiveQa'

type AnalysisMetric = {
  focus?: number | null
  participation?: number | null
  interaction?: number | null
  teacherGuidance?: number | null
  abnormalRate?: number | null
}

type AnalysisResultData = {
  summary?: { overall?: number | null; metrics?: AnalysisMetric }
  evidence?: Array<{
    evidence_id?: string
    // 后端证据里承载观察文本的字段是 fact，不是 observation。
    fact?: string
    limitations?: string[]
    confidence?: number
    source_ref?: string
    source_type?: string
  }>
  actions?: Array<{
    actionId?: string
    metricKey?: string
    currentValue?: number | null
    suggestion?: string
    evidenceIds?: string[]
  }>
}

export function ResultsPage() {
  const location = useLocation()
  // Mock 与生产两种模式都需要这个查询来决定默认任务，不能禁用。
  const jobsQuery = useQuery({ queryKey: ['jobs'], queryFn: listJobs })
  // Mock 模式才回退到演示任务。真实模式必须来自 URL 或任务列表——这里原先写死了
  // 一个演示 id，使 enabled 恒为真，未选任务时也会真的去请求后端并被 422 拒绝。
  // Mock 模式下列表本身就返回演示任务，不必在这里写死 id——
  // 写死的字符串会被打包器带进生产产物。
  // 与证据页同理：路由参数优先，查询参数只作兼容旧链接用。
  const params = useParams<{ jobId?: string }>()
  const jobId =
    params.jobId ?? new URLSearchParams(location.search).get('job_id') ?? jobsQuery.data?.[0]?.id
  const artifactsQuery = useQuery({
    queryKey: ['artifacts', jobId],
    queryFn: () => listArtifacts(jobId as string),
    enabled: Boolean(jobId),
  })
  const [artifactMessage, setArtifactMessage] = React.useState('')
  const artifacts = artifactsQuery.data ?? []
  const report =
    artifacts.find(item => String(item.kind).includes('report')) ??
    artifacts.find(item => String(item.mime).includes('markdown'))
  const resultArtifact = artifacts.find(
    item =>
      String(item.kind) === 'analysis_result' || String(item.mime) === 'application/json',
  )

  const analysisQuery = useQuery({
    queryKey: ['analysisResult', resultArtifact?.download_url],
    queryFn: async () => {
      const url = resultArtifact?.download_url
      if (!url) return null
      // 必须走带鉴权的取数：本地模式下产物地址是受保护的 /api/v1 端点，
      // 裸 fetch 会拿到 401，界面表现就是「结果页一直空着」。
      const blob = await fetchArtifactBlob(String(url))
      return JSON.parse(await blob.text()) as AnalysisResultData
    },
    enabled: Boolean(resultArtifact?.download_url),
  })

  const openReport = async () => {
    const url = report?.download_url
    if (!url) {
      setArtifactMessage('当前任务暂无原始报告产物')
      return
    }
    try {
      const objectUrl = await artifactObjectUrl(String(url))
      window.open(objectUrl, '_blank', 'noopener,noreferrer')
      setArtifactMessage('报告已在新标签页打开')
    } catch (error) {
      setArtifactMessage(error instanceof Error ? error.message : '打开报告失败')
    }
  }
  const downloadReport = async () => {
    const url = report?.download_url
    if (!url) {
      setArtifactMessage('当前任务暂无可下载报告')
      return
    }
    try {
      const objectUrl = await artifactObjectUrl(String(url))
      const anchor = document.createElement('a')
      anchor.href = objectUrl
      anchor.download = `${report?.kind ?? 'report'}.${String(report?.mime).includes('html') ? 'html' : 'md'}`
      anchor.click()
      // 立刻回收会让下载中断，等浏览器把内容取走再释放。
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 10_000)
      setArtifactMessage('报告下载已开始')
    } catch (error) {
      setArtifactMessage(error instanceof Error ? error.message : '下载报告失败')
    }
  }

  const data = analysisQuery.data
  const metrics = data?.summary?.metrics ?? {}
  const participationScore =
    data?.summary?.overall != null
      ? data.summary.overall
      : metrics.participation != null
        ? metrics.participation
        : null
  const evidenceItems = data?.evidence ?? []
  const actions = data?.actions ?? []
  // 指标可能全部为 null——模型没识别到任何行为标记时，指标就无法计算。
  // 这种情况下必须说明原因，而不是只显示「暂无数据」让用户以为系统坏了。
  const hasAnyMetric = [metrics.focus, metrics.interaction, metrics.participation].some(
    value => value != null,
  )
  // 「这份报告怎么来的」用到的两个事实：有几项指标真有值、任务最终停在哪个状态。
  const metricCount = [
    metrics.focus,
    metrics.interaction,
    metrics.participation,
    metrics.teacherGuidance,
    metrics.abnormalRate,
  ].filter(value => value != null).length
  const jobStatus = (jobsQuery.data ?? []).find(job => job.id === jobId)?.status

  return (
    <div className="page">
      <PageHeader
        eyebrow="结果"
        title="结果与问答"
        description={jobId ? `任务 ${jobId.slice(0, 8)} · 指标与报告均来自本次运行的确定性产物` : '还没有可查看的分析任务'}
        action={
          <div className="header-actions">
            <button className="secondary-button" onClick={openReport}>
              <IconExternal size={15} />
              查看原始报告
            </button>
            <button className="primary-button" onClick={downloadReport}>
              <IconDownload size={15} />
              下载报告
            </button>
          </div>
        }
      />

      {artifactMessage && (
        <div className="success-note" role="status">
          {artifactMessage}
        </div>
      )}

      {/* 三方联合不是架构图上的三角，而是这一页的内容分工：
          证据是观测者看的、数字是计算者算的、文字是表述者写的、
          能不能发是校验门定的。每一项都标出「谁做的、模型参不参与」。 */}
      <section className="panel provenance">
        <div className="panel-toolbar">
          <h2>这份报告怎么来的</h2>
          <span className="muted">同一份证据，三种角色，一道门</span>
        </div>
        <ol className="provenance-list">
          <li className="provenance-item role-observer">
            <span className="role-chip role-observer">观测者</span>
            <div>
              <b>{evidenceItems.length} 条证据</b>
              <p>
                来自画面与语音，每条都带 Evidence ID 与时间点；可以调视觉/语音模型，
                但只写「看到了什么」，不写数字。
              </p>
            </div>
          </li>
          <li className="provenance-item role-calculator">
            <span className="role-chip role-calculator">计算者</span>
            <div>
              <b>
                {metricCount > 0 ? `${metricCount} 项指标` : '本次没有可计算的指标'}
              </b>
              <p>
                指标由确定性代码从证据计数算出，模型不参与算术；算不出时留空，
                不写成 0。
              </p>
            </div>
          </li>
          <li className="provenance-item role-narrator">
            <span className="role-chip role-narrator">表述者</span>
            <div>
              <b>{report ? '报告文字已生成' : '本次没有报告产物'}</b>
              <p>
                把指标与证据写成结论；可以调文本模型，但不能改数字，也不能推断因果
                （情绪、能力、家庭）。
              </p>
            </div>
          </li>
          <li className="provenance-item role-gate">
            <span className="role-chip role-gate">校验门</span>
            <div>
              <b>
                {jobStatus === 'NEEDS_REVIEW'
                  ? '被拦下，转人工复核'
                  : jobStatus === 'SUCCEEDED'
                    ? '通过 16 项检查后发布'
                    : '未完成校验'}
              </b>
              <p>
                规则判定，不调模型：任何结论缺少证据编号或出现禁止推断，都会被拦下，
                产物一件不写。
              </p>
            </div>
          </li>
        </ol>
      </section>

      <div className="result-grid">
        {analysisQuery.isLoading ? (
          <section className="panel">
            <LoadingState label="正在载入分析产物…" />
          </section>
        ) : analysisQuery.isError ? (
          <section className="panel">
            <ErrorState
              message="分析产物读取失败"
              hint={
                analysisQuery.error instanceof Error
                  ? analysisQuery.error.message
                  : '产物可能已被清理，或存储目录不可访问。重新运行该任务可重新生成。'
              }
              onRetry={() => analysisQuery.refetch()}
            />
          </section>
        ) : !data ? (
          <section className="panel">
            <EmptyState message="当前任务暂无 AnalysisResult 产物，无法渲染真实指标。" />
          </section>
        ) : (
          <section className="panel result-overview">
            <div className="result-score">
              <div>
                <span className="eyebrow">课堂参与度</span>
                <strong>
                  {participationScore != null ? (
                    <>
                      {Math.round(participationScore)}
                      <span>/100</span>
                    </>
                  ) : (
                    '暂无数据'
                  )}
                </strong>
                <small>基于真实 AnalysisResult 汇总指标</small>
              </div>
              <div
                className="ring-chart"
                style={{
                  background: `radial-gradient(var(--surface) 62%, transparent 63%), conic-gradient(var(--accent) ${
                    participationScore != null ? Math.round(participationScore) : 0
                  }%, var(--surface-subtle) 0)`,
                }}
              >
                <span>
                  {participationScore != null ? `${Math.round(participationScore)}%` : '—'}
                </span>
              </div>
            </div>
            <div className="bar-metrics">
              <BarMetric label="注意力" value={metrics.focus ?? null} color="blue" />
              <BarMetric label="互动" value={metrics.interaction ?? null} color="amber" />
              <BarMetric label="任务参与" value={metrics.participation ?? null} color="green" />
            </div>
            {!hasAnyMetric && (
              <InfoBlock
                title="本次没有可计算的指标"
                text="模型在素材中未能给出可核查的行为计数（专注、低头读写、举手、讨论、分心），因此无法计算指标。常见原因是画面里缺少可辨识的课堂行为，或模型无法把可见学生可靠地分解到五类行为。证据与报告产物本身是完整的，可在下方「关键发现」查看模型实际描述的内容。"
                muted
              />
            )}
          </section>
        )}

        <section className="panel">
          <div className="panel-toolbar">
            <h2>关键发现</h2>
            {evidenceItems.length > 0 && (
              <span className="count-chip">{evidenceItems.length} 条证据</span>
            )}
          </div>
          {evidenceItems.length === 0 ? (
            <EmptyState message="该分析产物暂未包含可展示的证据条目。" />
          ) : (
            evidenceItems.slice(0, 4).map(item => (
              <div className="finding" key={item.evidence_id}>
                <span className="finding-icon">
                  <IconExternal size={14} />
                </span>
                <div>
                  <b>{item.fact ?? '未提供观察描述'}</b>
                  {item.evidence_id && <Citation id={String(item.evidence_id)} jobId={jobId} />}
                </div>
              </div>
            ))
          )}
          {actions.length > 0 && (
            <div className="finding">
              <span className="finding-icon">
                <IconAlert size={14} />
              </span>
              <div>
                <b>行动建议</b>
                <p>
                  {actions
                    .map(action => action.suggestion)
                    .filter(Boolean)
                    .slice(0, 2)
                    .join('；')}
                </p>
              </div>
            </div>
          )}
        </section>

        <section className="panel qa-panel">
          <div className="panel-toolbar">
            <div>
              <h2>报告问答</h2>
              <small className="muted">Evidence-first · 仅基于当前任务证据</small>
            </div>
          </div>
          {jobId ? (
            <InteractiveQa jobId={jobId} />
          ) : (
            <EmptyState message="还没有可提问的分析任务，请先在「新建分析」里提交一份课堂素材。" />
          )}
        </section>
      </div>
    </div>
  )
}
