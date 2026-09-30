/** @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { POLL_INTERVAL, isLiveStatus, shouldPoll } from '../lib/constants'

/**
 * 轮询节奏的契约测试。
 *
 * 起因：运行任务时服务端日志一直在重复输出同一组请求。根因不在后端，而在
 * 前端不止一处各自开着定时器打同一个接口。这类问题一旦回退，界面看起来
 * 完全正常——只是服务端日志变吵、机器白跑。因此把节奏与开关钉在这里。
 */

afterEach(() => {
  vi.restoreAllMocks()
})

describe('isLiveStatus', () => {
  it('把排队中和运行中视为需要刷新的状态', () => {
    expect(isLiveStatus('QUEUED')).toBe(true)
    expect(isLiveStatus('RUNNING')).toBe(true)
  })

  it('终态任务不再刷新', () => {
    for (const status of ['SUCCEEDED', 'FAILED', 'CANCELLED', 'NEEDS_REVIEW'] as const) {
      expect(isLiveStatus(status)).toBe(false)
    }
  })

  it('未定义状态不应被当成进行中（否则会为一个不存在的任务一直轮询）', () => {
    expect(isLiveStatus(undefined)).toBe(false)
  })
})

describe('shouldPoll', () => {
  it('页面可见时按给定间隔轮询', () => {
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    expect(shouldPoll(POLL_INTERVAL.activeJob)).toBe(POLL_INTERVAL.activeJob)
  })

  it('页面切到后台时停止轮询', () => {
    // 后台标签页继续按秒级打后端，是日志「一直重复」的一大来源：
    // 用户根本看不到界面，服务端却要一遍遍算。
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    expect(shouldPoll(POLL_INTERVAL.activeJob)).toBe(false)
  })
})

describe('POLL_INTERVAL', () => {
  it('侧栏任务列表的节奏应慢于当前任务', () => {
    // 侧栏只负责一行状态文字；如果它比当前任务还快，说明有人把两个
    // 定时器的职责搞混了。
    expect(POLL_INTERVAL.jobList).toBeGreaterThan(POLL_INTERVAL.activeJob)
  })

  it('间隔不能小到把服务端当成本地循环打', () => {
    // 5 秒是给人看的进度条下限；比这更快除了刷日志没有别的作用。
    expect(POLL_INTERVAL.activeJob).toBeGreaterThanOrEqual(5_000)
  })
})
