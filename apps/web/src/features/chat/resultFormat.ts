/**
 * 结果卡用到的纯格式化函数。
 *
 * 单独成文件是为了能被单测覆盖：`null` 与 `0` 的区别是本项目的核心口径
 * （分母缺失时拒绝计算，而不是填 0），这个区别必须锁住，不能只靠人眼。
 */

/** 产物类型 → 界面元信息。只列后端真实发布的五种。 */
export const ARTIFACT_META: Record<
  string,
  { label: string; ext: string; description: string }
> = {
  dashboard: { label: '可视化仪表盘', ext: '.html', description: '浏览器直接打开，含图表与指标' },
  report: { label: '分析报告', ext: '.md', description: 'Markdown 正文，含指标、证据与边界' },
  evidence: { label: '证据清单', ext: '.csv', description: '逐条证据与来源，可用 Excel 打开' },
  actions: { label: '行动建议', ext: '.csv', description: '仅对已测得指标生成，未知指标不出建议' },
  analysis_result: { label: '原始结果', ext: '.json', description: '完整结构化结果，供二次分析' },
}

/**
 * 指标值是 0–100 的百分数或 null。
 *
 * null 表示**分母缺失、系统拒绝计算**，不是 0。两者在界面上必须长得不一样，
 * 否则「没测到」会被读成「测出来是零」。
 */
export function formatMetricValue(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '暂无数据'
  return `${Number.isInteger(value) ? value : value.toFixed(1)}%`
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

/** 下载文件名：`<会话标题>-<产物类型><扩展名>`。标题里的非法字符要替换掉。 */
export function artifactFilename(artifact: { kind: string }, base: string): string {
  const meta = ARTIFACT_META[artifact.kind]
  const safeBase = base.replace(/[\\/:*?"<>|]+/g, '_').slice(0, 40) || '分析'
  return `${safeBase}-${artifact.kind || 'artifact'}${meta?.ext ?? ''}`
}
