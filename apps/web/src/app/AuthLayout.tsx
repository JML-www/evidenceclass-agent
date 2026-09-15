import React from 'react'
import {
  IconEvidence,
  IconEvaluation,
  IconReview,
  IconShield,
} from '../components/icons'

const POINTS = [
  { icon: <IconEvidence size={16} />, text: '每个结论都关联到具体 Evidence ID' },
  { icon: <IconShield size={16} />, text: '不做身份、情绪与能力推断' },
  { icon: <IconReview size={16} />, text: '人工复核闭环与审计留痕' },
  { icon: <IconEvaluation size={16} />, text: '离线可复现的评测口径' },
]

/** 登录/注册共用的左右分栏外壳：左侧品牌叙事，右侧表单。 */
export function AuthLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="auth-shell">
      <aside className="auth-aside">
        <div className="auth-aside__inner">
          <div className="auth-aside__brand">
            <span className="brand-mark">灵</span>
            <span>
              <b>灵眸智课</b>
              <small>EvidenceClass Agent</small>
            </span>
          </div>

          <h2 className="auth-aside__headline">
            让每一句课堂结论，
            <br />
            都能回到证据。
          </h2>
          <p className="auth-aside__sub">
            上传课堂素材，Agent 生成带时间戳的可核查观察，并在人工复核闭环中收敛成报告。
          </p>

          <ul className="auth-aside__points">
            {POINTS.map(point => (
              <li key={point.text}>
                <span className="auth-aside__point-icon">{point.icon}</span>
                {point.text}
              </li>
            ))}
          </ul>
        </div>

        <p className="auth-aside__foot">本地模型 · 媒体默认只保存在当前工作区</p>
      </aside>

      <main className="auth-main">
        <div className="auth-compact-brand">
          <span className="brand-mark tiny">灵</span>
          <b>灵眸智课</b>
        </div>
        <div className="auth-card">{children}</div>
      </main>
    </div>
  )
}
