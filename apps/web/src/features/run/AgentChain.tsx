import React from 'react'
import type { AgentRole, AgentStep } from '../../types'

/**
 * 三智能体协作链。
 *
 * 运行轨迹原先只是一串按时间排的节点，看不出「这是谁干的、交给了谁」。
 * 这里把节点按角色聚合，保留顺序与交接关系，但没有画成三角循环图——
 * 那样好看却不可点，用户仍然不知道某一步归谁。
 *
 * 三条规则刻意做成可点：点某个角色只看它做的步骤，再点一次取消。
 */

const ROLE_ORDER: AgentRole[] = ['observer', 'calculator', 'narrator', 'gate']

const ROLE_META: Record<
  AgentRole,
  { name: string; duty: string; handoff: string; model: string }
> = {
  observer: {
    name: '观测者',
    duty: '看素材出观察',
    handoff: '交出证据',
    model: '调视觉/语音模型',
  },
  calculator: {
    name: '计算者',
    duty: '只算指标',
    handoff: '交出数字',
    model: '不调模型',
  },
  narrator: {
    name: '表述者',
    duty: '把结果写成话',
    handoff: '交出报告文字',
    model: '调文本模型',
  },
  gate: {
    name: '校验门',
    duty: '不过就不发布',
    handoff: '拦住或放行',
    model: '规则判定',
  },
}

function roleOf(step: AgentStep): AgentRole {
  return (step.role ?? 'gate') as AgentRole
}

export function AgentChain({
  steps,
  active,
  onToggle,
}: {
  steps: AgentStep[]
  active: AgentRole | null
  onToggle: (role: AgentRole | null) => void
}) {
  const groups = React.useMemo(() => {
    const map = new Map<AgentRole, AgentStep[]>()
    for (const role of ROLE_ORDER) map.set(role, [])
    for (const step of steps) map.get(roleOf(step))?.push(step)
    return map
  }, [steps])

  return (
    <div className="chain" role="group" aria-label="三智能体协作链">
      {ROLE_ORDER.map((role, index) => {
        const items = groups.get(role) ?? []
        const meta = ROLE_META[role]
        const failed = items.some(item => item.status === 'failed')
        const running = items.some(item => item.status === 'running')
        const state = failed ? 'failed' : running ? 'running' : items.length ? 'done' : 'idle'
        const isActive = active === role
        return (
          <React.Fragment key={role}>
            {index > 0 && (
              // 箭头只画图形：交接内容写在角色卡自己的「交出…」一行，
              // 再在 32px 里竖排一个「交」字只会挤成一列。
              <span
                className={`chain-arrow${role === 'gate' ? ' chain-arrow--gate' : ''}`}
                aria-hidden="true"
                title={role === 'gate' ? '写完还要过校验门' : '交接'}
              >
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none">
                  <path
                    d="M4.5 12h13M13 7.5 17.5 12 13 16.5"
                    stroke="currentColor"
                    strokeWidth="1.6"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              </span>
            )}
            <button
              type="button"
              className={`chain-node role-${role} state-${state}${isActive ? ' is-active' : ''}`}
              aria-pressed={isActive}
              onClick={() => onToggle(isActive ? null : role)}
              title={`${meta.name}：${meta.duty}（${meta.model}）`}
            >
              <span className="chain-node__top">
                <b>{meta.name}</b>
                <span className="chain-node__count">
                  {items.length ? `${items.length} 步` : '未参与'}
                </span>
              </span>
              <span className="chain-node__duty">{meta.duty}</span>
              <span className="chain-node__handoff">{meta.handoff}</span>
              <span className="chain-node__model">{meta.model}</span>
            </button>
          </React.Fragment>
        )
      })}
    </div>
  )
}

/** 当前筛选的角色说明。放在链下面一行，避免用户忘了自己点过筛选。 */
export function ChainHint({
  role,
  count,
  onClear,
}: {
  role: AgentRole
  count: number
  onClear: () => void
}) {
  const meta = ROLE_META[role]
  return (
    <div className="chain-hint" role="status">
      只看「{meta.name}」的 {count} 步 —— {meta.duty}（{meta.model}）
      <button type="button" className="text-button" onClick={onClear}>
        显示全部
      </button>
    </div>
  )
}
