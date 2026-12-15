import React from 'react'
import { useQuery } from '@tanstack/react-query'
import { getEvaluationSummary, isMockApi } from '../../api/client'
import { ErrorState, InfoBlock, KeyValue, LoadingState, PageHeader } from '../../components'
import { IconEvaluation, IconInfo } from '../../components/icons'

/**
 * 评测口径说明。
 *
 * 这一页曾经把数据集条数写死在组件里（感知 52），而清单文件写的是 142——
 * 界面上的数字与它自己声称的来源对不上。现在所有数字来自
 * `/api/v1/evaluation/summary`，并逐项给出「清单声明 / 文件实际 / 是否一致」。
 */

const METRIC_DEFINITIONS = [
  { name: '证据可追溯率', description: '结论能关联到一个具体 Evidence ID 的比例。' },
  { name: '确定性覆盖率', description: '观察结论附带确定性结果（非纯 LLM 解释）的比例。' },
  { name: '引用准确率', description: '检索数据集中引用指向正确原始材料的比例。' },
  { name: '复核一致性', description: '人工复核与模型建议一致的案例比例。' },
]

function formatTime(value?: string | null): string {
  if (!value) return '—'
  const parsed = Date.parse(value)
  if (Number.isNaN(parsed)) return value
  const date = new Date(parsed)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function EvaluationPage() {
  const summaryQuery = useQuery({
    queryKey: ['evaluationSummary'],
    queryFn: getEvaluationSummary,
    enabled: !isMockApi,
    staleTime: 60_000,
  })
  const summary = summaryQuery.data
  const datasets = summary?.datasets ?? []
  const manifest = summary?.manifest

  return (
    <div className="page">
      <PageHeader
        eyebrow="评测"
        title="评测中心"
        description="离线评测数据集、逐项核对与评测口径。所有数字来自数据集清单与文件本身，不在界面里写死。"
      />

      {isMockApi ? (
        <section className="panel">
          <EmptyHint text="当前是离线示例模式，不连接后端，因此读不到数据集清单。" />
        </section>
      ) : summaryQuery.isLoading ? (
        <section className="panel">
          <LoadingState label="正在读取数据集清单…" />
        </section>
      ) : summaryQuery.isError ? (
        <section className="panel">
          <ErrorState message="读取评测清单失败" onRetry={() => summaryQuery.refetch()} />
        </section>
      ) : !summary?.available ? (
        <section className="panel">
          <EmptyHint text={summary?.reason ?? '找不到数据集清单，无法展示评测数据。'} />
        </section>
      ) : (
        <>
          <div className="metric-grid">
            {datasets.map(dataset => (
              <div
                className={`metric-card ${dataset.verified ? 'tone-green' : 'tone-danger'}`}
                key={dataset.name}
              >
                <span className="metric-icon">
                  <IconEvaluation size={17} />
                </span>
                <div>
                  <span>{dataset.name}</span>
                  {/* 显示文件实际条数，而不是清单里抄来的数字。 */}
                  <strong>{dataset.actual_records}</strong>
                  <small>
                    条样本 · 清单声明 {dataset.declared_records}
                    {dataset.verified ? ' ✓' : ' ✗'}
                  </small>
                </div>
              </div>
            ))}
          </div>

          <section className="panel eval-section">
            <div className="panel-toolbar">
              <h2>数据集核对</h2>
              <span className={summary.all_verified ? 'count-chip' : 'count-chip is-warn'}>
                {summary.all_verified ? '清单与文件一致' : '存在不一致，需修正清单'}
              </span>
            </div>

            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>数据集</th>
                    <th className="numeric">清单声明</th>
                    <th className="numeric">文件实际</th>
                    <th>校验</th>
                    <th>sha256</th>
                  </tr>
                </thead>
                <tbody>
                  {datasets.map(dataset => (
                    <tr key={dataset.name}>
                      <td>
                        <b>{dataset.name}</b>
                        <small className="mono dataset-path">{dataset.path}</small>
                      </td>
                      <td className="numeric muted">{dataset.declared_records}</td>
                      <td className="numeric">{dataset.actual_records}</td>
                      <td>
                        <span className={dataset.verified ? 'verify-ok' : 'verify-bad'}>
                          {dataset.verified ? '一致' : '不一致'}
                        </span>
                      </td>
                      <td className="mono muted">{dataset.sha256_prefix || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="eval-meta">
              {manifest && (
                <>
                  清单版本 {manifest.version ?? '—'} · 清单更新 {formatTime(manifest.updated_at)} ·
                  切分{' '}
                  {Object.entries(manifest.splits ?? {})
                    .map(([key, value]) => `${key} ${Math.round(value * 100)}%`)
                    .join(' / ') || '—'}
                  {manifest.authorization_status
                    ? ` · 授权状态 ${manifest.authorization_status}`
                    : ''}
                  {manifest.private_assets ? ' · 含隐私资产' : ' · 不含隐私资产'}
                </>
              )}
            </div>

            {manifest?.synthetic && (
              <InfoBlock
                title="这些是合成数据，不能当作模型精度"
                text="数据集是自建的确定性 fixture（含按文档定义的合成观察误差模型），因此它只能验证链路与校验逻辑是否生效，不能用来声称检测准确率。论文中引用时必须标注「合成数据」。"
                muted
              />
            )}
          </section>

          <section className="panel eval-section">
            <div className="panel-toolbar">
              <h2>评测运行</h2>
              <span className="muted">共 {summary.runs_total} 次</span>
            </div>
            {summary.runs.length === 0 ? (
              <EmptyHint text="还没有评测运行记录。跑完离线评测后，这里会显示版本、指标与产物引用。" />
            ) : (
              <div className="stack">
                {summary.runs.map(run => (
                  <div key={`${run.dataset_version}-${run.created_at}`} className="eval-run">
                    <KeyValue label="数据集版本" value={run.dataset_version} />
                    <KeyValue label="系统版本" value={run.system_version} />
                    <KeyValue label="运行时间" value={formatTime(run.created_at)} />
                    <KeyValue
                      label="指标"
                      value={Object.entries(run.metrics)
                        .map(([key, value]) => `${key}=${String(value)}`)
                        .join(' · ') || '未记录'}
                    />
                  </div>
                ))}
              </div>
            )}
          </section>
        </>
      )}

      <section className="panel eval-section">
        <div className="panel-header">
          <h2>指标定义</h2>
        </div>
        <div className="panel-body stack">
          {METRIC_DEFINITIONS.map(metric => (
            <InfoBlock key={metric.name} title={metric.name} text={metric.description} />
          ))}
        </div>
      </section>

      <section className="panel eval-section callout">
        <span>
          <IconInfo size={16} />
        </span>
        <div>
          <b>为什么这里不写「准确率」</b>
          <p>
            感知数据集是确定性 fixture，标注与观测由同一套规则生成；在这样的数据上报准确率，
            数字只反映生成器而不是模型。需要真实精度时，应使用授权的真实课堂素材并做双人标注，
            再通过 <code>scripts/accept-stage-11.ps1</code> 生成报告。
          </p>
        </div>
      </section>
    </div>
  )
}

function EmptyHint({ text }: { text: string }) {
  return (
    <div className="state-box">
      <span className="state-icon">
        <IconInfo size={20} />
      </span>
      <p>{text}</p>
    </div>
  )
}
