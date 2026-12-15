import React from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  addWorkspaceMember,
  checkModel,
  clearSession,
  createModelEndpoint,
  currentWorkspaceId,
  deleteModelEndpoint,
  getMe,
  getModels,
  getSystemInfo,
  getWorkspacePolicy,
  isMockApi,
  listWorkspaceMembers,
  listWorkspaces,
  removeWorkspaceMember,
  resetWorkspaceScopedState,
  setCurrentWorkspace,
  updateModels,
  updateWorkspaceMember,
  updateWorkspacePolicy,
  type ModelCatalog,
  type ModelEndpointInput,
  type ModelOption,
} from '../../api/client'
import { ErrorState, InfoBlock, KeyValue, LoadingState, PageHeader } from '../../components'
import { IconShield } from '../../components/icons'

/** 默认模型名。用户只需看到一个能认的名字。 */
function shortLabel(catalog: ModelCatalog, id: string, capability: 'text' | 'vision'): string {
  return optionFor(catalog, id, capability)?.label ?? id
}

function optionFor(
  catalog: ModelCatalog | undefined,
  id: string,
  capability: 'text' | 'vision',
): ModelOption | undefined {
  if (!catalog || !id) return undefined
  const pool = capability === 'text' ? catalog.text_models : catalog.vision_models
  return pool.find(item => item.id === id)
}

/**
 * 出境策略是否足以放行某个外部模型。
 *
 * 规则来自后端 `packages/model_gateway/egress.py`：文本外发需要
 * `text_external_allowed` 或更宽的 `media_external_allowed`；影像外发只有
 * `media_external_allowed` 才够——允许文本出境**不等于**允许课堂影像出境。
 */
function egressAllows(policy: string, capability: 'text' | 'vision'): boolean {
  return capability === 'vision'
    ? policy === 'media_external_allowed'
    : policy !== 'local_only'
}

const PRIVACY_BOUNDARIES = [
  '不做学生身份识别（人脸 / 姓名归属）。',
  '不做情绪或心理状态推断。',
  '不做学习能力或成绩归因。',
  '不做医学或发育诊断。',
  '所有结论仅描述可见的可观测课堂行为，并关联到 Evidence。',
]

/** 角色顺序按权限从低到高，方便选择器阅读。 */
const ROLE_OPTIONS = [
  { value: 'VIEWER', label: '只读' },
  { value: 'REVIEWER', label: '复核员' },
  { value: 'ANALYST', label: '分析员' },
  { value: 'OWNER', label: '所有者' },
]

const ROLE_HINTS: Record<string, string> = {
  OWNER: '配置工作区、管理成员、删除数据',
  ANALYST: '创建分析任务并查看结果',
  REVIEWER: '处理人工复核',
  VIEWER: '仅查看结果',
}

/** 角色代码 → 中文名，界面上不直接暴露 OWNER/VIEWER 这类枚举。 */
function roleLabel(role?: string | null): string {
  if (!role) return '未知'
  const found = ROLE_OPTIONS.find(item => item.value === role.toUpperCase())
  return found?.label ?? role
}

/**
 * 出境策略选项。
 *
 * ``''`` 表示**不设工作区值**、跟随服务端部署默认。它必须在选项里，而不是
 * 只靠「不选任何一个」隐式表达：服务端一旦调整默认值，界面得能让用户看到
 * 自己现在到底跟的是谁——否则「界面显示 local_only、服务端其实是
 * media_external_allowed」这种分歧就只能靠读代码解释。
 */
const POLICY_OPTIONS = [
  {
    value: '',
    label: '跟随服务端默认',
    hint: '由服务端的环境变量决定；当前默认值见下方。',
  },
  {
    value: 'local_only',
    label: '仅本地模型',
    hint: '任何外部 Provider 调用都会被代码阻止。',
  },
  {
    value: 'text_external_allowed',
    label: '允许文本外发',
    hint: '脱敏文本可发给外部模型；课堂影像仍然留在本机。',
  },
  {
    value: 'media_external_allowed',
    label: '允许影像外发',
    hint: '明确授权后，课堂影像才可发送给外部模型。',
  },
]

/** 把策略值翻成人话。生效值来自后端，可能是选项之外的任何取值。 */
function policyLabel(value: string): string {
  return POLICY_OPTIONS.find(item => item.value === value)?.label ?? value
}

export function SettingsPage() {
  const queryClient = useQueryClient()

  const meQuery = useQuery({ queryKey: ['me'], queryFn: getMe, enabled: !isMockApi })
  // 运行环境由服务端自述：数据库、对象存储、执行方式都不能靠前端猜。
  const systemQuery = useQuery({
    queryKey: ['systemInfo'],
    queryFn: getSystemInfo,
    enabled: !isMockApi,
    staleTime: 60_000,
  })
  const system = systemQuery.data
  const membersQuery = useQuery({
    queryKey: ['workspace-members'],
    queryFn: listWorkspaceMembers,
    enabled: !isMockApi,
  })
  const policyQuery = useQuery({
    queryKey: ['workspace-policy'],
    queryFn: getWorkspacePolicy,
    enabled: !isMockApi,
  })
  const modelsQuery = useQuery({
    queryKey: ['models'],
    queryFn: getModels,
  })
  const catalog = modelsQuery.data

  const [inviteEmail, setInviteEmail] = React.useState('')
  const [inviteRole, setInviteRole] = React.useState('VIEWER')
  const [busy, setBusy] = React.useState(false)
  const [notice, setNotice] = React.useState('')
  const [failure, setFailure] = React.useState('')
  // 自建端点表单。默认值给本机 Ollama 的常见地址——它是「换基底模型」
  // 最常见的第一步，填一个能直接用的值比留空更省事。
  const [endpointForm, setEndpointForm] = React.useState<ModelEndpointInput>({
    label: '',
    base_url: 'http://127.0.0.1:11434/v1',
    api_key: '',
    text_model: '',
    vision_model: '',
  })

  const isOwner = meQuery.data?.role === 'OWNER'
  const members = membersQuery.data ?? []
  // `policy` 是**生效值**（工作区显式设置或服务端默认），权限判断与提示都用它。
  const policy = policyQuery.data?.egress_policy ?? 'local_only'
  // 单选按钮要选中的是「用户的设置」，而不是生效值：两者在「跟随默认」时不同。
  const policySelection = policyQuery.data?.egress_policy_explicit ?? ''
  const deploymentPolicy = policyQuery.data?.deployment_egress_policy ?? ''
  const policyInherited = policyQuery.data?.egress_policy_source === 'deployment'

  // 云端模型是否真的会被调用取决于出境策略。两者不一致时用户会在跑任务时
  // 才发现问题，所以提前算出来用于提示。
  const cloudOptions = (
    [
      optionFor(catalog, catalog?.chat_model ?? '', 'text'),
      optionFor(catalog, catalog?.vision_model ?? '', 'vision'),
    ] as Array<ModelOption | undefined>
  ).filter((item): item is ModelOption => item !== undefined && item.external)
  const egressBlocksCloud = cloudOptions.some(item => !egressAllows(policy, item.capability))

  const me = meQuery.data
  const workspacesQuery = useQuery({
    queryKey: ['workspaces'],
    queryFn: listWorkspaces,
    enabled: !isMockApi,
    staleTime: 60_000,
  })
  const workspaces = workspacesQuery.data ?? []
  const activeWorkspaceId = currentWorkspaceId() ?? me?.workspace_id ?? ''
  const workspaceName =
    workspaces.find(item => item.workspace_id === activeWorkspaceId)?.name ??
    me?.workspace_name ??
    '我的工作区'

  const logout = () => {
    clearSession()
    queryClient.clear()
    if (isMockApi) {
      window.location.assign('/login')
      return
    }
    window.location.assign('/login')
  }

  const switchWorkspace = (workspaceId: string) => {
    if (workspaceId === activeWorkspaceId) return
    setCurrentWorkspace(workspaceId)
    resetWorkspaceScopedState()
    queryClient.clear()
    window.location.assign('/jobs')
  }

  const run = async (action: () => Promise<void>, success: string) => {
    setBusy(true)
    setNotice('')
    setFailure('')
    try {
      await action()
      setNotice(success)
    } catch (error) {
      setFailure(error instanceof Error ? error.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const invite = (event: React.FormEvent) => {
    event.preventDefault()
    const email = inviteEmail.trim()
    void run(async () => {
      await addWorkspaceMember(email, inviteRole)
      setInviteEmail('')
      await queryClient.invalidateQueries({ queryKey: ['workspace-members'] })
    }, `已把 ${email} 加入工作区（${inviteRole}）`)
  }

  const changeRole = (userId: string, email: string, role: string) =>
    void run(async () => {
      await updateWorkspaceMember(userId, email, role)
      await queryClient.invalidateQueries({ queryKey: ['workspace-members'] })
    }, `已把 ${email} 的角色改为 ${role}`)

  const removeMember = (userId: string, email: string) =>
    void run(async () => {
      await removeWorkspaceMember(userId)
      await queryClient.invalidateQueries({ queryKey: ['workspace-members'] })
    }, `已移除 ${email}`)

  const changePolicy = (value: string) =>
    void run(async () => {
      // 选项里的 '' 表示「不设工作区值」，发给服务端时必须显式转成 null，
      // 否则会被当成一个非法取值（而不是「清除」）。
      await updateWorkspacePolicy(value || null)
      await queryClient.invalidateQueries({ queryKey: ['workspace-policy'] })
      // 模型页也要跟着刷新：出境策略与「云端模型能否被调用」是绑在一起展示的。
      await queryClient.invalidateQueries({ queryKey: ['models'] })
    }, value
      ? `数据出境策略已更新为「${policyLabel(value)}」`
      : `已改为跟随服务端默认（当前 ${policyLabel(deploymentPolicy) || '未指定'}）`)

  const saveModels = (chatModel: string | null, visionModel: string | null) =>
    void run(async () => {
      await updateModels(chatModel, visionModel)
      await queryClient.invalidateQueries({ queryKey: ['models'] })
    }, '模型选择已更新，之后的任务会使用新模型')

  const endpoints = catalog?.endpoints ?? []

  const saveEndpoint = (event: React.FormEvent) => {
    event.preventDefault()
    void run(async () => {
      await createModelEndpoint({
        ...endpointForm,
        text_model: endpointForm.text_model?.trim() || null,
        vision_model: endpointForm.vision_model?.trim() || null,
      })
      // 目录是服务端派生的：重新拉一次，新端点才会出现在上面的下拉里。
      await queryClient.invalidateQueries({ queryKey: ['models'] })
      setEndpointForm({
        label: '',
        base_url: 'http://127.0.0.1:11434/v1',
        api_key: '',
        text_model: '',
        vision_model: '',
      })
    }, '端点已保存。现在可以在上面的「文本模型 / 视觉模型」下拉里选到它。')
  }

  const removeEndpoint = (endpointId: string, label: string) =>
    void run(async () => {
      await deleteModelEndpoint(endpointId)
      await queryClient.invalidateQueries({ queryKey: ['models'] })
    }, `已删除端点「${label}」`)

  /**
   * 一次测完两条链路。
   *
   * 分成两个按钮会让用户犹豫「该点哪个」；而两条链路本来就是一次分析都要用到的，
   * 任何一个不通任务都跑不起来。所以合并为一个动作，按顺序测、一起报结果。
   */
  const testBoth = async () => {
    if (!catalog) return
    setBusy(true)
    setNotice('')
    setFailure('')
    const results: string[] = []
    const problems: string[] = []
    try {
      for (const [capability, label] of [
        ['text', '文本模型'],
        ['vision', '视觉模型'],
      ] as const) {
        const model = capability === 'text' ? catalog.chat_model : catalog.vision_model
        const result = await checkModel(model, capability)
        if (result.ok) {
          const latency = result.latency_ms != null ? `（${result.latency_ms}ms）` : ''
          results.push(`${label}可用${latency}`)
        } else {
          problems.push(`${label}：${result.detail}`)
        }
      }
    } catch (error) {
      problems.push(error instanceof Error ? error.message : '测试失败')
    } finally {
      if (problems.length) setFailure(`连接测试未通过 —— ${problems.join('；')}`)
      else setNotice(`连接正常：${results.join('，')}`)
      setBusy(false)
    }
  }

  return (
    <div className="page narrow">
      <PageHeader
        eyebrow="设置"
        title="设置与模型能力"
        description="当前接入的模型、成员权限、数据出境策略与隐私边界。能力范围之外的内容不会被声称或推断。"
      />

      {notice && (
        <div className="success-note" role="status">
          {notice}
        </div>
      )}
      {failure && (
        <div className="form-error" role="alert">
          {failure}
        </div>
      )}

      <section className="panel settings-section">
        <h3 className="section-title">运行环境</h3>
        {isMockApi ? (
          <KeyValue label="数据来源" value="前端内置示例数据（未连接后端）" />
        ) : systemQuery.isLoading ? (
          <p className="muted-line">正在读取服务端配置…</p>
        ) : system ? (
          <>
            {/* 这里曾经写死「后端服务与 PostgreSQL」。本地零依赖模式跑的是 SQLite，
                界面却在陈述一件不成立的事，用户按这个前提排查只会更困惑。 */}
            <KeyValue label="数据库" value={system.database_label} />
            <KeyValue label="对象存储" value={system.object_store_label} />
            <KeyValue label="执行方式" value={system.worker_label} />
            <KeyValue
              label="分析链路"
              value="抽帧 · 视觉观察 · 语音转写 · 画面文字（按素材可用性自动跳过）"
            />
            {!system.object_store_durable && (
              <InfoBlock
                title="产物不会持久保存"
                text="当前对象存储是进程内内存态：服务重启后报告、指标与媒体都会丢失，数据库里会留下指向空对象的记录。长期使用请设置 EVIDENCECLASS_OBJECT_STORE=file（本地）或 minio（集群）。"
                muted
              />
            )}
            {!system.worker_isolated && (
              <InfoBlock
                title="执行与分析在同一个进程"
                text="当前由 API 进程直接执行分析，适合单机演示与实验；并发压力大时应改用 Celery 队列，把执行与接口分开。"
                muted
              />
            )}
          </>
        ) : (
          <p className="muted-line">暂时读不到服务端配置。</p>
        )}
      </section>

      <section className="panel settings-section">
        <h3 className="section-title">成员与权限</h3>
        {isMockApi ? (
          <InfoBlock
            title="离线示例模式"
            text="当前是纯前端示例模式，不连接后端，因此没有真实的成员数据。"
            muted
          />
        ) : (
          <>
            {members.length === 0 && <p className="muted-line">暂无成员。</p>}
            {members.map(member => (
              <div className="member-row" key={member.user_id}>
                <span className="member-email">{member.email}</span>
                <select
                  className="member-role"
                  aria-label={`${member.email} 的角色`}
                  value={member.role}
                  disabled={!isOwner || busy}
                  onChange={event => changeRole(member.user_id, member.email, event.target.value)}
                >
                  {ROLE_OPTIONS.map(option => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
                <button
                  className="secondary-button"
                  disabled={!isOwner || busy}
                  onClick={() => removeMember(member.user_id, member.email)}
                >
                  移除
                </button>
              </div>
            ))}

            {isOwner ? (
              <form className="member-invite" onSubmit={invite}>
                <input
                  className="text-input"
                  type="email"
                  placeholder="对方的注册邮箱"
                  aria-label="邀请邮箱"
                  value={inviteEmail}
                  onChange={event => setInviteEmail(event.target.value)}
                  required
                />
                <select
                  className="member-role"
                  aria-label="邀请角色"
                  value={inviteRole}
                  onChange={event => setInviteRole(event.target.value)}
                >
                  {ROLE_OPTIONS.map(option => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
                <button className="primary-button" type="submit" disabled={busy}>
                  邀请
                </button>
              </form>
            ) : (
              <InfoBlock
                title="需要所有者权限"
                text="只有 Owner 可以邀请成员或调整角色；其余角色只能查看。"
                muted
              />
            )}

            <div className="role-hints">
              {ROLE_OPTIONS.map(option => (
                <div className="role-hint" key={option.value}>
                  <b>{option.label}</b>
                  <span>{ROLE_HINTS[option.value]}</span>
                </div>
              ))}
            </div>
          </>
        )}
      </section>

      <section className="panel settings-section">
        <h3 className="section-title">
          <IconShield size={15} />
          数据出境策略
        </h3>
        <p className="muted-line">
          决定这个工作区的数据能否发送给外部模型。默认严格：课堂影像只在本地处理。
        </p>
        <p className="muted-line">
          当前生效：<b>{policyLabel(policy)}</b>
          {policyInherited
            ? `（跟随服务端默认${deploymentPolicy ? `：${policyLabel(deploymentPolicy)}` : ''}）`
            : '（工作区已显式设置）'}
        </p>
        <div className="policy-options">
          {POLICY_OPTIONS.map(option => (
            <label
              className={`policy-option${policySelection === option.value ? ' selected' : ''}`}
              key={option.value || 'inherit'}
            >
              <input
                type="radio"
                name="egress-policy"
                value={option.value}
                checked={policySelection === option.value}
                disabled={!isOwner || busy || isMockApi}
                onChange={() => changePolicy(option.value)}
              />
              <span>
                <b>{option.label}</b>
                <em>
                  {option.value === ''
                    ? `由服务端环境变量决定，当前默认：${policyLabel(deploymentPolicy) || '未指定'}。`
                    : option.hint}
                </em>
              </span>
            </label>
          ))}
        </div>
        {!isMockApi && !isOwner && (
          <InfoBlock title="只读" text="只有 Owner 可以修改出境策略。" muted />
        )}
      </section>

      <section className="panel settings-section">
        <h3 className="section-title">模型能力</h3>
        {isMockApi ? (
          <InfoBlock
            title="离线示例模式"
            text="当前不连接后端，模型选择不生效。启动服务后这里会显示可选的模型。"
            muted
          />
        ) : modelsQuery.isLoading ? (
          <LoadingState label="正在读取可用模型…" />
        ) : modelsQuery.isError || !catalog ? (
          <ErrorState onRetry={() => modelsQuery.refetch()} />
        ) : (
          <>
            {/* 只在真的会出问题时提示，正常状态下不出现任何说明文字。 */}
            {!catalog.glm_api_key_configured && (
              <InfoBlock
                title="缺少 API Key"
                text="服务端未配置 GLM_API_KEY，云端模型无法调用。请写入 .env.local 后重启，或改选「离线」模型。"
              />
            )}
            {catalog.glm_api_key_configured && egressBlocksCloud && (
              <InfoBlock
                title="出境策略会拦下云端调用"
                text="当前策略不允许把数据发给外部模型，请先调整下方的「数据出境策略」。"
              />
            )}

            <label className="field-label" htmlFor="settings-chat-model">
              文本模型
            </label>
            <select
              id="settings-chat-model"
              value={catalog.selected_chat_model ?? ''}
              disabled={!isOwner || busy}
              onChange={event =>
                void saveModels(event.target.value || null, catalog.selected_vision_model)
              }
            >
              <option value="">默认（{shortLabel(catalog, catalog.chat_model, 'text')}）</option>
              {catalog.text_models.map(option => (
                <option key={option.id} value={option.id}>
                  {option.label}
                  {/* label 里已经写了「（离线）」的，不要再补一个——
                      现在会出现「本地 Qwen（离线）（离线）」。 */}
                  {!option.external && !option.label.includes('离线') ? '（离线）' : ''}
                </option>
              ))}
            </select>

            <label className="field-label" htmlFor="settings-vision-model">
              视觉模型
            </label>
            <select
              id="settings-vision-model"
              value={catalog.selected_vision_model ?? ''}
              disabled={!isOwner || busy}
              onChange={event =>
                void saveModels(catalog.selected_chat_model, event.target.value || null)
              }
            >
              <option value="">默认（{shortLabel(catalog, catalog.vision_model, 'vision')}）</option>
              {catalog.vision_models.map(option => (
                <option key={option.id} value={option.id}>
                  {option.label}
                  {/* label 里已经写了「（离线）」的，不要再补一个——
                      现在会出现「本地 Qwen（离线）（离线）」。 */}
                  {!option.external && !option.label.includes('离线') ? '（离线）' : ''}
                </option>
              ))}
            </select>

            <div className="model-actions">
              <button className="secondary-button" disabled={busy} onClick={testBoth}>
                测试连接
              </button>
              {!isOwner && <span className="muted">只有所有者可以切换模型</span>}
            </div>

            <p className="muted-line">
              语音与文字识别在本地运行，不需要联网。
            </p>

            {/* 换基底模型的入口。放在「模型能力」里面而不是单独一页：
                用户在这里选模型，发现列表里没有自己的模型时，答案应该就在同一屏。 */}
            <details className="endpoint-box" open={endpoints.length > 0}>
              <summary>自建端点（换成你自己的模型）</summary>
              <p className="muted-line">
                填一个 OpenAI 兼容地址即可，保存后就能在上面两个下拉里选到它。
                地址是 127.0.0.1 / localhost 时不算数据出境；指向其它主机时按云端处理，
                受上面的出境策略约束。密钥明文保存在本机数据库，界面不回显。
              </p>

              {endpoints.length > 0 && (
                <ul className="endpoint-list">
                  {endpoints.map(item => (
                    <li key={item.id}>
                      <div className="endpoint-list__id">
                        <b>{item.label}</b>
                        <small>{item.base_url}</small>
                        <small>
                          {[
                            item.text_model ? `文本 ${item.text_model}` : '',
                            item.vision_model ? `视觉 ${item.vision_model}` : '',
                          ]
                            .filter(Boolean)
                            .join(' · ') || '未填写模型名'}
                          {item.has_api_key ? ' · 已填密钥' : ' · 无密钥'}
                        </small>
                      </div>
                      <button
                        type="button"
                        className="secondary-button"
                        disabled={!isOwner || busy}
                        onClick={() => removeEndpoint(item.id, item.label)}
                      >
                        删除
                      </button>
                    </li>
                  ))}
                </ul>
              )}

              <form className="endpoint-form" onSubmit={saveEndpoint}>
                <label>
                  <span className="field-label">名称</span>
                  <input
                    value={endpointForm.label}
                    required
                    maxLength={64}
                    placeholder="例如 本机 vLLM"
                    disabled={!isOwner || busy}
                    onChange={event =>
                      setEndpointForm({ ...endpointForm, label: event.target.value })
                    }
                  />
                </label>
                <label>
                  <span className="field-label">地址（OpenAI 兼容）</span>
                  <input
                    value={endpointForm.base_url}
                    required
                    pattern="^https?://.*"
                    placeholder="http://127.0.0.1:11434/v1"
                    disabled={!isOwner || busy}
                    onChange={event =>
                      setEndpointForm({ ...endpointForm, base_url: event.target.value })
                    }
                  />
                </label>
                <label>
                  <span className="field-label">API Key（可留空）</span>
                  <input
                    type="password"
                    value={endpointForm.api_key}
                    autoComplete="off"
                    placeholder="本机部署通常不需要"
                    disabled={!isOwner || busy}
                    onChange={event =>
                      setEndpointForm({ ...endpointForm, api_key: event.target.value })
                    }
                  />
                </label>
                <label>
                  <span className="field-label">文本模型名（可留空）</span>
                  <input
                    value={endpointForm.text_model ?? ''}
                    placeholder="例如 qwen2.5-7b-instruct"
                    disabled={!isOwner || busy}
                    onChange={event =>
                      setEndpointForm({ ...endpointForm, text_model: event.target.value })
                    }
                  />
                </label>
                <label>
                  <span className="field-label">视觉模型名（可留空）</span>
                  <input
                    value={endpointForm.vision_model ?? ''}
                    placeholder="例如 qwen2.5-vl-7b"
                    disabled={!isOwner || busy}
                    onChange={event =>
                      setEndpointForm({ ...endpointForm, vision_model: event.target.value })
                    }
                  />
                </label>
                <button className="primary-button" type="submit" disabled={!isOwner || busy}>
                  保存端点
                </button>
              </form>
            </details>
          </>
        )}
      </section>

      <section className="panel settings-section">
        <h3 className="section-title">
          <IconShield size={15} />
          隐私与边界
        </h3>
        <div className="boundary-list">
          {PRIVACY_BOUNDARIES.map(item => (
            <div className="boundary-item" key={item}>
              <span className="boundary-dot" />
              {item}
            </div>
          ))}
        </div>
        <InfoBlock
          title="关于能力声明"
          text="当前模型仅用于生成可核查的课堂行为观察；凡超出上述边界的推断均不会发生，报告也不会包含身份、情绪、能力或诊断结论。"
          muted
        />
      </section>

      {/* 侧栏底部那一行账号入口不够显眼，这里再给一个明确的出口。 */}
      <section className="panel settings-section">
        <h3 className="section-title">账号与工作空间</h3>
        <KeyValue label="登录邮箱" value={me?.email ?? '未登录'} />
        <KeyValue label="当前工作空间" value={workspaceName} />
        <KeyValue label="我的角色" value={roleLabel(me?.role)} />

        {workspaces.length > 1 && (
          <>
            <label className="field-label" htmlFor="settings-workspace">
              切换工作空间
            </label>
            <select
              id="settings-workspace"
              value={activeWorkspaceId}
              onChange={event => switchWorkspace(event.target.value)}
            >
              {workspaces.map(item => (
                <option key={item.workspace_id} value={item.workspace_id}>
                  {item.name}
                </option>
              ))}
            </select>
          </>
        )}

        <div className="agent-logout-row">
          <span className="muted">退出后需要重新输入密码登录</span>
          <button className="secondary-button" onClick={logout}>
            退出登录
          </button>
        </div>
      </section>
    </div>
  )
}
