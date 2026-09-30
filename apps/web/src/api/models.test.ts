/** @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 模型目录客户端的行为契约。
 *
 * 设置页的模型选择器完全依赖这几个函数。它们出错的方式很安静：目录读不回来
 * 界面就是一片空白，用户只会以为「这个功能没做」，而不会想到是接口挂了。
 */

let fetchMock: ReturnType<typeof vi.fn>

beforeEach(() => {
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  window.localStorage.clear()
  // client.ts 在 vitest 下 import.meta.env.DEV 为 true，默认走 Mock 分支；
  // 显式关掉才能测真实网络路径。
  vi.stubEnv('VITE_USE_MOCK_API', 'false')
})

afterEach(() => {
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

async function loadClient() {
  vi.resetModules()
  return import('./client')
}

function jsonResponse(body: unknown, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    text: async () => JSON.stringify(body),
    blob: async () => new Blob([JSON.stringify(body)]),
  }
}

const CATALOG = {
  workspace_id: 'ws-1',
  text_models: [
    {
      id: 'glm-4.7-flash',
      label: 'GLM-4.7-Flash',
      provider: 'zhipu-glm',
      capability: 'text',
      free: true,
      external: true,
      context_window: 200000,
      max_output_tokens: 128000,
      summary: '主力免费模型',
      advisory_concurrency: 2,
    },
  ],
  vision_models: [
    {
      id: 'glm-4.6v-flash',
      label: 'GLM-4.6V-Flash',
      provider: 'zhipu-glm',
      capability: 'vision',
      free: true,
      external: true,
      context_window: 128000,
      max_output_tokens: 32000,
      summary: '免费视觉模型',
      advisory_concurrency: 3,
    },
  ],
  chat_model: 'glm-4.7-flash',
  vision_model: 'glm-4.6v-flash',
  selected_chat_model: null,
  selected_vision_model: null,
  glm_api_key_configured: true,
  glm_base_url: 'https://open.bigmodel.cn/api/paas/v4',
  local_qwen_configured: false,
  funasr_base_url: '',
  egress_policy: 'media_external_allowed',
}

describe('模型目录客户端', () => {
  it('读取目录时带上鉴权头与工作区头', async () => {
    window.localStorage.setItem('evidenceclass.access_token', 'token-abc')
    window.localStorage.setItem('evidenceclass.workspace_id', 'ws-1')
    fetchMock.mockResolvedValue(jsonResponse(CATALOG))

    const { getModels } = await loadClient()
    const catalog = await getModels()

    expect(catalog.chat_model).toBe('glm-4.7-flash')
    expect(catalog.vision_model).toBe('glm-4.6v-flash')
    const [url, init] = fetchMock.mock.calls[0]
    expect(String(url)).toContain('/models')
    const headers = new Headers((init as RequestInit).headers)
    expect(headers.get('Authorization')).toBe('Bearer token-abc')
    expect(headers.get('X-Workspace-ID')).toBe('ws-1')
  })

  it('更新选择时两个字段都发送，null 表示改回跟随默认', async () => {
    fetchMock.mockResolvedValue(jsonResponse(CATALOG))

    const { updateModels } = await loadClient()
    await updateModels('glm-4.7-flash', null)

    const [, init] = fetchMock.mock.calls[0]
    const request = init as RequestInit
    expect(request.method).toBe('PUT')
    // 只传一个字段会让「我到底改了什么」依赖于读后端实现，因此必须都传。
    expect(JSON.parse(String(request.body))).toEqual({
      chat_model: 'glm-4.7-flash',
      vision_model: null,
    })
  })

  it('连通性测试把模型与能力一起送出去', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ ok: true, model: 'glm-4.6v-flash', capability: 'vision', detail: '调用成功' }),
    )

    const { checkModel } = await loadClient()
    const result = await checkModel('glm-4.6v-flash', 'vision')

    expect(result.ok).toBe(true)
    const [, init] = fetchMock.mock.calls[0]
    const request = init as RequestInit
    expect(request.method).toBe('POST')
    expect(JSON.parse(String(request.body))).toEqual({
      model: 'glm-4.6v-flash',
      capability: 'vision',
    })
  })

  it('整批 GET 请求不会因为返回 401 而静默返回空目录', async () => {
    // 令牌失效时应当抛错并把用户送回登录页，而不是让界面显示「没有可用模型」。
    fetchMock.mockResolvedValue(jsonResponse({ code: 'UNAUTHORIZED' }, 401))

    const { getModels } = await loadClient()
    await expect(getModels()).rejects.toThrow()

    const [, init] = fetchMock.mock.calls[0]
    expect(init).toBeDefined()
  })
})
