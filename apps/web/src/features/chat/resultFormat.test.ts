import { describe, expect, it } from 'vitest'
import { ARTIFACT_META, artifactFilename, formatBytes, formatMetricValue } from './resultFormat'

describe('formatMetricValue', () => {
  it('keeps null distinct from zero', () => {
    // 这是全项目的核心口径：null = 分母缺失、拒绝计算；0 = 真的测到 0。
    // 两者若显示成同一个样子，「没测到」就会被读成「测出来是零」。
    expect(formatMetricValue(null)).toBe('暂无数据')
    expect(formatMetricValue(undefined)).toBe('暂无数据')
    expect(formatMetricValue(0)).toBe('0%')
  })

  it('renders integers without a decimal point and fractions with one', () => {
    expect(formatMetricValue(100)).toBe('100%')
    expect(formatMetricValue(62.5)).toBe('62.5%')
    expect(formatMetricValue(Number.NaN)).toBe('暂无数据')
  })
})

describe('formatBytes', () => {
  it('labels unknown sizes instead of printing 0 B', () => {
    expect(formatBytes(0)).toBe('—')
    expect(formatBytes(-1)).toBe('—')
  })

  it('scales units', () => {
    expect(formatBytes(512)).toBe('512 B')
    expect(formatBytes(2048)).toBe('2.0 KB')
    expect(formatBytes(3 * 1024 * 1024)).toBe('3.0 MB')
  })
})

describe('artifactFilename', () => {
  it('appends the extension of a registered artifact kind', () => {
    expect(artifactFilename({ kind: 'report' }, '第三节课')).toBe('第三节课-report.md')
  })

  it('keeps unknown kinds without inventing an extension', () => {
    expect(artifactFilename({ kind: 'mystery' }, 'x')).toBe('x-mystery')
  })

  it('strips characters that break downloads on Windows', () => {
    expect(artifactFilename({ kind: 'evidence' }, 'a/b:c*d?e')).toBe('a_b_c_d_e-evidence.csv')
  })

  it('falls back to a readable base when the title is empty', () => {
    expect(artifactFilename({ kind: 'dashboard' }, '')).toBe('分析-dashboard.html')
  })
})

describe('ARTIFACT_META', () => {
  it('covers exactly the five artifacts the worker publishes', () => {
    expect(Object.keys(ARTIFACT_META).sort()).toEqual([
      'actions',
      'analysis_result',
      'dashboard',
      'evidence',
      'report',
    ])
  })
})
