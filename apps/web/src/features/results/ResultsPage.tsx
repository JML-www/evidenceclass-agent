import React from 'react'
import { useLocation } from 'react-router-dom'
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
  const jobId =
    new URLSearchParams(location.search).get('job_id') ?? jobsQuery.data?.[0]?.id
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

  return (
    <div className="page">
      <PageHeader
        eyebrow="结果"
        title="结果与问答"
        description={jobId ? `本次课堂分析 · ${jobId}` : '还没有可查看的分析任务'}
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

      <div className="result-grid">
        {analysisQuery.isLoading ? (
          <LoadingState label="正在载入分析产物…" />
        ) : analysisQuery.isError ? (
          <ErrorState onRetry={() => analysisQuery.refetch()} />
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
                text="模型在素材中识别到的行为标记（专注、低头、举手、讨论、分心）全部为 0，而指标需要行为计数作为输入，因此无法计算。常见原因是画面里缺少可辨识的课堂行为，或当前本地模型（0.8B）的行为识别能力不足。证据与报告产物本身是完整的，可在下方「关键发现」查看模型实际描述的内容。"
                muted
              />
            )}
          </section>
        )}

        <section className="panel">
          <div className="panel-toolbar">
            <h2>关键发现</h2>
            {evidenceItems.length > 0 && (
              <span className="review-state review-pending">{evidenceItems.length} 条证据</span>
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
