import React from 'react'
import { useLocation, useNavigate, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  fetchAssetBlobUrl,
  fetchJobFrame,
  formatClock,
  isMockApi,
  listAssets,
  listEvidence,
  listJobs,
} from '../../api/client'
import { EmptyState, ErrorState, LoadingState, PageHeader } from '../../components'
import { IconDownload, IconFileText, IconImage } from '../../components/icons'

/**
 * 证据浏览器。
 *
 * 这一版围绕「证据必须能回到视频里的一个时刻」重排：
 *  - 左栏是按时间排序的证据清单，每行固定宽度的时间列（mm:ss / 全局）；
 *  - 右栏给出该时刻的画面（视频任务直接放播放器并自动定位，图片任务放静帧）、
 *    一行定位信息（时间 · 帧号 · 素材），再下面是观察与适用边界；
 *  - 模型没给置信度就不显示百分比，没有确定性结果就只留一行指路，
 *    不再让每个条目都背一段重复的长解释。
 */
export function EvidencePage() {
  const navigate = useNavigate()
  const location = useLocation()
  const jobsQuery = useQuery({ queryKey: ['jobs'], queryFn: listJobs })
  // 路由里的 id 优先：直接打开 /t/<id>/evidence 时地址栏没有 job_id 查询参数，
  // 只看查询参数会静默退回到「最近一个任务」，于是这一页显示的是别的任务的证据。
  const params = useParams<{ jobId?: string }>()
  const jobId =
    params.jobId ?? new URLSearchParams(location.search).get('job_id') ?? jobsQuery.data?.[0]?.id

  const evidenceQuery = useQuery({
    queryKey: ['evidence', jobId],
    queryFn: () => listEvidence(jobId as string),
    enabled: Boolean(jobId),
  })
  const assetsQuery = useQuery({
    queryKey: ['assets', jobId],
    queryFn: () => listAssets(jobId as string),
    enabled: Boolean(jobId) && !isMockApi,
  })

  const [selected, setSelected] = React.useState<string | null>(null)
  const [sourceFilter, setSourceFilter] = React.useState('全部')
  const [order, setOrder] = React.useState<'time' | 'reverse'>('time')
  const [message, setMessage] = React.useState('')

  const allEvidence = evidenceQuery.data ?? []
  const sourceTypes = [...new Set(allEvidence.map(item => item.sourceType))]
  const evidence = React.useMemo(() => {
    const filtered = allEvidence.filter(
      item => sourceFilter === '全部' || item.sourceType === sourceFilter,
    )
    // 时间轴顺序是默认视角：证据的价值就在于「哪一刻发生了什么」。
    const withTime = [...filtered].sort((a, b) => {
      const left = a.timestampSec ?? Number.MAX_SAFE_INTEGER
      const right = b.timestampSec ?? Number.MAX_SAFE_INTEGER
      return order === 'time' ? left - right : right - left
    })
    return withTime
  }, [allEvidence, sourceFilter, order])

  const current = evidence.find(item => item.id === selected) ?? evidence[0]

  // 源素材：视频任务要放播放器，必须拿到素材 id 与 mime。
  const sourceAsset = (assetsQuery.data ?? []).find(
    asset => String(asset.role) === 'source',
  )
  const assetId = sourceAsset ? String(sourceAsset.asset_id ?? sourceAsset.id ?? '') : ''
  const assetMime = String(sourceAsset?.mime ?? '')
  const isVideo = assetMime.startsWith('video/')
  const isImage = assetMime.startsWith('image/')
  // 结构化任务（上传的是一份 JSON 负载）没有画面可截：向帧接口要图只会拿到 422，
  // 界面再显示「取不到画面」就成了自找的错误。
  const hasPicture = Boolean(assetMime) && (isVideo || isImage)

  const [assetUrl, setAssetUrl] = React.useState<string | null>(null)
  React.useEffect(() => {
    if (!jobId || !assetId || !isVideo) {
      setAssetUrl(null)
      return
    }
    let objectUrl: string | null = null
    let cancelled = false
    void fetchAssetBlobUrl(jobId, assetId).then(url => {
      if (cancelled) {
        if (url) URL.revokeObjectURL(url)
        return
      }
      objectUrl = url
      setAssetUrl(url)
    })
    return () => {
      cancelled = true
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [jobId, assetId, isVideo])

  // 静帧：图片任务，或视频播放器不可用时兜底。
  const [frameUrl, setFrameUrl] = React.useState<string | null>(null)
  const [frameState, setFrameState] = React.useState<'idle' | 'loading' | 'missing'>('idle')
  React.useEffect(() => {
    const atSeconds = current?.timestampSec
    if (!jobId || atSeconds == null || !hasPicture || (isVideo && assetUrl)) {
      setFrameUrl(null)
      setFrameState('idle')
      return
    }
    let objectUrl: string | null = null
    let cancelled = false
    setFrameState('loading')
    void fetchJobFrame(jobId, atSeconds).then(url => {
      if (cancelled) {
        if (url) URL.revokeObjectURL(url)
        return
      }
      objectUrl = url
      setFrameUrl(url)
      setFrameState(url ? 'idle' : 'missing')
    })
    return () => {
      cancelled = true
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [jobId, current?.id, current?.timestampSec, isVideo, hasPicture, assetUrl])

  // 播放器：证据切换时把进度条定位到这一刻。
  const videoRef = React.useRef<HTMLVideoElement | null>(null)
  React.useEffect(() => {
    const node = videoRef.current
    const atSeconds = current?.timestampSec
    if (!node || atSeconds == null) return
    const seek = () => {
      try {
        node.currentTime = atSeconds
      } catch {
        /* seek 在元数据就绪前可能抛错，忽略即可 */
      }
    }
    if (node.readyState >= 1) seek()
    else node.addEventListener('loadedmetadata', seek, { once: true })
  }, [assetUrl, current?.id, current?.timestampSec])

  const exportCsv = () => {
    const body = [
      'evidence_id,time_seconds,time_clock,source_type,frame_ref,fact,confidence',
      ...evidence.map(item =>
        [
          item.id,
          item.timestampSec ?? '',
          item.time,
          item.sourceType,
          item.frameRef,
          item.observation,
          item.confidence ?? '',
        ]
          .map(value => `"${String(value).replaceAll('"', '""')}"`)
          .join(','),
      ),
    ].join('\n')
    const url = URL.createObjectURL(new Blob([body], { type: 'text/csv;charset=utf-8' }))
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `evidence-${jobId ?? 'job'}.csv`
    anchor.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
    setMessage(`已导出 ${evidence.length} 条证据（含时间点）`)
  }

  const copyCitation = async () => {
    if (!current) return
    const text = [
      current.id,
      current.time ? `@${current.time}` : '（全局观察，无时间点）',
      current.observation,
    ].join(' · ')
    try {
      await navigator.clipboard?.writeText(text)
      setMessage('证据引用已复制')
    } catch {
      setMessage(text)
    }
  }

  const sourceLabel = (value: string) => {
    if (value === '全部') return '全部来源'
    const found = allEvidence.find(item => item.sourceType === value)
    return found?.source ?? value
  }

  return (
    <div className="page">
      <PageHeader
        eyebrow="证据"
        title="证据浏览器"
        description="每条观察都锚定到素材里的一个时刻，可回到当时的画面核对。"
        action={
          <div className="ev-toolbar">
            {sourceTypes.length > 1 && (
              <select
                aria-label="证据来源"
                value={sourceFilter}
                onChange={event => setSourceFilter(event.target.value)}
              >
                <option value="全部">全部来源</option>
                {sourceTypes.map(type => (
                  <option key={type} value={type}>
                    {sourceLabel(type)}
                  </option>
                ))}
              </select>
            )}
            <button className="secondary-button" onClick={exportCsv}>
              <IconDownload size={15} />
              导出证据清单
            </button>
          </div>
        }
      />

      {message && (
        <div className="success-note" role="status">
          {message}
        </div>
      )}

      <div className="ev-layout">
        <section className="panel ev-list">
          <div className="ev-list-head">
            <b>{evidence.length} 条证据</b>
            <button
              type="button"
              onClick={() => setOrder(value => (value === 'time' ? 'reverse' : 'time'))}
            >
              {order === 'time' ? '按时间正序 ↓' : '按时间倒序 ↑'}
            </button>
          </div>
          {evidenceQuery.isLoading ? (
            <LoadingState label="正在加载证据…" />
          ) : evidenceQuery.isError ? (
            <ErrorState onRetry={() => evidenceQuery.refetch()} />
          ) : evidence.length === 0 ? (
            <EmptyState />
          ) : (
            <div className="ev-rows">
              {evidence.map(item => (
                <button
                  key={item.id}
                  type="button"
                  className={current?.id === item.id ? 'ev-row is-active' : 'ev-row'}
                  onClick={() => setSelected(item.id)}
                >
                  <span className={item.time ? 'ev-row-time' : 'ev-row-time is-untimed'}>
                    {item.time || '全局'}
                  </span>
                  <span className="ev-row-main">
                    <span className="ev-row-text">{item.observation}</span>
                    <span className="ev-row-meta">
                      <span className="tag">{item.source}</span>
                      {item.confidence != null && <span>{Math.round(item.confidence * 100)}%</span>}
                    </span>
                  </span>
                </button>
              ))}
            </div>
          )}
        </section>

        <section className="panel ev-detail">
          {!current ? (
            <EmptyState />
          ) : (
            <>
              <div className="ev-detail-head">
                <div>
                  <div className="eyebrow">{current.source}</div>
                  <div className="ev-detail-title">
                    <span className={current.time ? 'ev-clock' : 'ev-clock is-untimed'}>
                      {current.time || '全局观察'}
                    </span>
                    {current.confidence != null && (
                      <span className="tag">置信度 {Math.round(current.confidence * 100)}%</span>
                    )}
                  </div>
                </div>
                <div className="ev-detail-actions">
                  <button className="secondary-button" onClick={copyCitation}>
                    <IconFileText size={15} />
                    复制引用
                  </button>
                  <button
                    className="secondary-button"
                    onClick={() => navigate(`/t/${jobId}/reviews?job_id=${jobId}`)}
                  >
                    提交复核
                  </button>
                </div>
              </div>

              <div className="ev-locate">
                <span>
                  画面时间
                  <b>{current.time || '整段素材'}</b>
                </span>
                {current.frameRef && (
                  <span>
                    帧号 <code>{current.frameRef}</code>
                  </span>
                )}
                {assetMime && (
                  <span>
                    源素材 <b>{assetMime}</b>
                  </span>
                )}
                <span>
                  证据编号 <code>{current.id}</code>
                </span>
              </div>

              {isVideo && assetUrl ? (
                <div className="ev-media">
                  <video
                    ref={videoRef}
                    src={assetUrl}
                    controls
                    preload="metadata"
                    data-testid="evidence-video"
                  />
                </div>
              ) : frameUrl ? (
                <div className="ev-media">
                  <img src={frameUrl} alt={`证据 ${current.id} 对应的画面`} />
                </div>
              ) : (
                <div className="ev-media">
                  <div className="ev-media-empty">
                    <IconImage size={26} />
                    <span>
                      {!hasPicture && assetMime
                        ? '结构化输入没有画面'
                        : current.time
                          ? frameState === 'loading'
                            ? '正在调取画面…'
                            : '这一时刻的画面取不到'
                          : '这条是整段素材的全局观察'}
                    </span>
                    <small>
                      {!hasPicture && assetMime
                        ? '这次分析用的是结构化数据（例如指标 JSON），没有对应的视频帧或图片可定位；证据本身仍可逐条核对。'
                        : current.time
                        ? sourceAsset
                          ? '来源素材可能已被清理，或该时间点超出素材时长。重新运行任务可以重建证据与画面。'
                          : '该任务的来源素材已不在存储中（可能是本地对象目录被清理）。重新运行任务可重建证据。'
                        : '全局观察描述的是整段素材的总体情况，没有对应的单一时刻，因此不提供定位。'}
                    </small>
                    {current.time && hasPicture && (
                      <button
                        className="text-button"
                        onClick={() => navigate(`/t/${jobId}/run?job_id=${jobId}`)}
                      >
                        去运行轨迹重新运行
                      </button>
                    )}
                  </div>
                </div>
              )}

              <div className="ev-sections">
                <section className="ev-section">
                  <header>
                    <h3>原始观察</h3>
                  </header>
                  <p>{current.observation}</p>
                </section>

                {current.limitations.length > 0 && (
                  <section className="ev-section">
                    <header>
                      <h3>适用边界</h3>
                      <span>模型自己声明的不可推断项</span>
                    </header>
                    <ul>
                      {current.limitations.map(item => (
                        <li key={item}>{item}</li>
                      ))}
                    </ul>
                  </section>
                )}

                <section className="ev-section">
                  <header>
                    <h3>确定性结果</h3>
                  </header>
                  {current.deterministic ? (
                    <p>{current.deterministic}</p>
                  ) : (
                    <p className="ev-hint">
                      指标由分析产物统一计算，不随单条证据返回。请到
                      <a onClick={() => navigate(`/t/${jobId}/results?job_id=${jobId}`)}> 结果与问答 </a>
                      查看本次任务的指标。
                    </p>
                  )}
                </section>
              </div>
            </>
          )}
        </section>
      </div>
    </div>
  )
}
