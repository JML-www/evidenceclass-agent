import React from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { listJobs } from '../api/client'
import { BrandMark } from '../components'
import { IconArrowRight, IconEvidence, IconNew, IconShield, IconUpload } from '../components/icons'
import { modeText, relativeTime, statusText, statusTone, workspacePath } from '../lib/constants'

/**
 * 首页：没有选中任务时的落地页。
 *
 * 对标 agent 工具的"空会话"：不摆一堆统计卡片，只回答一个问题——现在能做什么。
 */
export function LandingPage() {
  const navigate = useNavigate()
  const jobsQuery = useQuery({ queryKey: ['jobs'], queryFn: listJobs })
  const recent = (jobsQuery.data ?? []).slice(0, 6)

  return (
    <div className="agent-landing">
      <header className="agent-hero">
        <BrandMark size={52} />
        <h1>开始一次课堂分析</h1>
        <p>
          上传课堂图片或短视频，智能体会把结论逐条落到可回溯的证据上：
          每条结论都能定位到具体时刻与画面区域，没有证据支撑的结论不会被输出。
        </p>
        <div className="agent-hero-actions">
          <button className="primary-button" onClick={() => navigate('/new')}>
            <IconNew size={16} />
            新建分析
          </button>
          <Link className="secondary-button" to="/jobs">
            查看全部任务
            <IconArrowRight size={15} />
          </Link>
        </div>
        {/* 三个智能体的分工写在入口，而不是只写在论文里：用户第一眼就知道
            「看、算、写」是三件不同的事，最后一道门不由模型决定。 */}
        <p className="agent-hero-roles">
          <span className="role-chip role-observer">观测者看</span>
          <span aria-hidden="true">→</span>
          <span className="role-chip role-calculator">计算者算</span>
          <span aria-hidden="true">→</span>
          <span className="role-chip role-narrator">表述者写</span>
          <span aria-hidden="true">→</span>
          <span className="role-chip role-gate">校验门放行</span>
        </p>
      </header>

      <section className="agent-steps">
        <div className="agent-step">
          <span className="agent-step-icon">
            <IconUpload size={17} />
          </span>
          <b>1 · 上传素材</b>
          <p>单图用于快速验证；短视频会按统一时间轴抽帧，并读取语音与画面文字。</p>
        </div>
        <div className="agent-step">
          <span className="agent-step-icon">
            <IconEvidence size={17} />
          </span>
          <b>2 · 看证据</b>
          <p>观测标签只有六类可直接看见的行为，指标由确定性代码计算，模型不参与算术。</p>
        </div>
        <div className="agent-step">
          <span className="agent-step-icon">
            <IconShield size={17} />
          </span>
          <b>3 · 复核与报告</b>
          <p>不确定的结论进入人工复核；确认后生成报告，并可针对报告限定范围提问。</p>
        </div>
      </section>

      <section className="agent-recent">
        <div className="agent-recent-head">
          <h2>最近任务</h2>
          {recent.length > 0 && <Link to="/jobs">全部</Link>}
        </div>

        {jobsQuery.isLoading ? (
          <p className="agent-rail-empty">正在载入…</p>
        ) : recent.length === 0 ? (
          <p className="agent-rail-empty">
            还没有任务。先点「新建分析」提交一份课堂素材，执行记录会出现在这里。
          </p>
        ) : (
          <div className="agent-recent-grid">
            {recent.map(job => (
              <button
                key={job.id}
                className="agent-recent-card"
                onClick={() => navigate(workspacePath(job.id, 'run'))}
              >
                <span className={`agent-job-dot tone-${statusTone[job.status]}`} />
                <span className="agent-recent-body">
                  <b>{job.title || job.id.slice(0, 8)}</b>
                  <small>
                    {statusText[job.status]} · {modeText[job.mode]} · {relativeTime(job.createdAt)}
                  </small>
                </span>
                <IconArrowRight size={14} />
              </button>
            ))}
          </div>
        )}
      </section>
    </div>
  )
}
