/** @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 事件流重连行为的契约测试。
 *
 * 起因：原来的 ``streamJobEvents`` 只在页面挂载时连一次，断线之后异常被
 * 调用方吞掉，流就永久断了。界面从此只能靠轮询过日子——这正是服务端日志
 * 里 ``GET /jobs/{id}`` 反复出现的原因之一。现在重连做进了这个函数里，
 * 下面这些用例把「什么时候该重连、什么时候该停」钉死。
 */

/** 构造一个可控的 SSE 响应体。 */
function streamResponse(frames: string[], { close = true } = {}) {
  const encoder = new TextEncoder()
  let index = 0
  const body = {
    getReader() {
      return {
        read: async () => {
          if (index >= frames.length) {
            if (close) return { done: true, value: undefined }
            // 永不结束：用来模拟连接一直挂着。
            await new Promise(() => undefined)
          }
          const value = encoder.encode(frames[index])
          index += 1
          return { done: false, value }
        },
      }
    },
  }
  return { ok: true, status: 200, body }
}

let fetchMock: ReturnType<typeof vi.fn>

beforeEach(() => {
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  window.localStorage.clear()
  // client.ts 在开发态（vitest 的 import.meta.env.DEV 为 true）默认走 Mock 分支，
  // 那样根本不会发请求。这里显式关掉，被测的才是真实网络路径。
  vi.stubEnv('VITE_USE_MOCK_API', 'false')
})

afterEach(() => {
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

async function loadModule() {
  // 必须在 stubEnv 之后重新加载，模块顶层的 USE_MOCK 是导入时求值的常量。
  vi.resetModules()
  return import('./client')
}

describe('streamJobEvents', () => {
  it('收到终态事件后结束，不再重连', async () => {
    const { streamJobEvents } = await loadModule()
    fetchMock.mockResolvedValue(
      streamResponse([
        'id: 1\nevent: job.running\ndata: {"progress": 40}\n\n',
        'id: 2\nevent: job.succeeded\ndata: {"job_status": "SUCCEEDED"}\n\n',
      ]),
    )

    const events: string[] = []
    let doneCalled = false
    await streamJobEvents('job-1', event => events.push(event.type), {
      onDone: () => {
        doneCalled = true
      },
    })

    expect(events).toEqual(['job.running', 'job.succeeded'])
    expect(doneCalled).toBe(true)
    // 只连了一次：终态之后重连会被服务端立刻关闭，纯属白打请求。
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('流被对端掐断时自动重连，并沿用 Last-Event-ID 续传', async () => {
    const { streamJobEvents } = await loadModule()
    // 第一轮：只给一条事件就断掉（模拟服务端重启 / 代理掐连接）。
    fetchMock.mockResolvedValueOnce(
      streamResponse(['id: 7\nevent: job.running\ndata: {"progress": 40}\n\n']),
    )
    // 第二轮：给出终态，验证重连后能继续推进。
    fetchMock.mockResolvedValueOnce(
      streamResponse(['id: 8\nevent: job.succeeded\ndata: {"job_status": "SUCCEEDED"}\n\n']),
    )

    const events: string[] = []
    const states: string[] = []
    // 退避首跳是 2 秒（1_000 * 2^1）。用真实定时器把它等过去，比伪造
    // window.setTimeout 更接近实际行为，也不会把测试引向实现细节。
    await streamJobEvents('job-2', event => events.push(event.type), {
      onState: state => states.push(state),
    })

    expect(events).toEqual(['job.running', 'job.succeeded'])
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(states).toContain('reconnecting')

    // 第二次请求必须带上续传游标，否则重连会重复处理已消费的事件。
    // rawRequest 会把头整理成 Headers 实例，所以按 Headers 读取。
    const retryInit = fetchMock.mock.calls[1][1] as RequestInit
    const headers = new Headers(retryInit.headers)
    expect(headers.get('Last-Event-ID')).toBe('7')
  }, 15_000)

  it('鉴权失效（401）时不重连，避免在登录页门口空转', async () => {
    const { streamJobEvents } = await loadModule()
    // rawRequest 在 401 时会清除令牌并抛「登录状态已失效」，这里模拟该结果。
    fetchMock.mockResolvedValue({ ok: false, status: 401, body: null })

    const states: string[] = []
    await streamJobEvents('job-3', () => undefined, { onState: s => states.push(s) })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(states.at(-1)).toBe('closed')
  })

  it('4xx 不重连：任务级错误重试没有意义', async () => {
    const { streamJobEvents } = await loadModule()
    fetchMock.mockResolvedValue({ ok: false, status: 404, body: null })

    await streamJobEvents('job-4', () => undefined, {})

    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('心跳注释不产生业务事件', async () => {
    const { streamJobEvents } = await loadModule()
    fetchMock.mockResolvedValue(
      streamResponse([
        ': heartbeat\n\n',
        'id: 3\nevent: job.failed\ndata: {"job_status": "FAILED"}\n\n',
      ]),
    )

    const events: string[] = []
    await streamJobEvents('job-5', event => events.push(event.type), {})

    expect(events).toEqual(['job.failed'])
  })

  it('事件体不是合法 JSON 时丢掉这一条，不炸掉整条流', async () => {
    const { streamJobEvents } = await loadModule()
    fetchMock.mockResolvedValue(
      streamResponse([
        'id: 4\nevent: job.running\ndata: {not json}\n\n',
        'id: 5\nevent: job.succeeded\ndata: {"job_status": "SUCCEEDED"}\n\n',
      ]),
    )

    const events: { type: string; payload: Record<string, unknown> }[] = []
    await streamJobEvents('job-6', event => events.push(event), {})

    expect(events.map(e => e.type)).toEqual(['job.running', 'job.succeeded'])
    expect(events[0].payload).toEqual({})
    expect(events[1].payload.job_status).toBe('SUCCEEDED')
  })
})
