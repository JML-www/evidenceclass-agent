import React from 'react'
import { Link, Navigate, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  UNAUTHORIZED_EVENT,
  clearSession,
  createWorkspace,
  currentWorkspaceId,
  getMe,
  isMockApi,
  listJobs,
  listWorkspaces,
  resetWorkspaceScopedState,
  setCurrentWorkspace,
} from '../api/client'
import { BrandMark } from '../components'
import {
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconMenu,
  IconMoon,
  IconNew,
  IconRefresh,
  IconSun,
} from '../components/icons'
import {
  POLL_INTERVAL,
  isLiveStatus,
  modeText,
  relativeTime,
  shouldPoll,
  statusText,
  statusTone,
  toolItems,
  workspacePath,
} from '../lib/constants'

/**
 * 应用外壳：左侧「新建 + 任务列表 + 工具区」，右侧当前内容。
 *
 * 与旧版的区别：旧版是九个平级后台页（任务中心 / 新建 / Agent Run / 证据 /
 * 复核 / 结果 / 知识库 / 评测 / 设置），用户要来回跳；现在以任务为中心——
 * 侧栏直接列出任务，选中后进入该任务的工作台，跨页签切换而不离开上下文。
 */
export function AppShell() {
  const location = useLocation()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [railOpen, setRailOpen] = React.useState(false)
  const [accountOpen, setAccountOpen] = React.useState(false)
  const [creatingWorkspace, setCreatingWorkspace] = React.useState(false)
  const [workspaceDraft, setWorkspaceDraft] = React.useState('')
  const [workspacePending, setWorkspacePending] = React.useState(false)
  const [menuMessage, setMenuMessage] = React.useState('')
  const [theme, setTheme] = React.useState<'dark' | 'light' | null>(() => {
    const stored = window.localStorage.getItem('evidenceclass.theme')
    return stored === 'dark' || stored === 'light' ? stored : null
  })

  React.useEffect(() => {
    if (theme) document.documentElement.setAttribute('data-theme', theme)
    else document.documentElement.removeAttribute('data-theme')
  }, [theme])

  // 没有令牌时一个请求都不要发：否则会在跳转登录页之前先打两发 401，
  // 日志里全是噪音，也让"未登录为什么在请求"难以解释。
  const token = window.localStorage.getItem('evidenceclass.access_token')
  const authed = isMockApi || Boolean(token)

  const meQuery = useQuery({
    queryKey: ['me'],
    queryFn: getMe,
    enabled: !isMockApi && authed,
    staleTime: 5 * 60_000,
  })
  // 工作空间列表：切换器要列出当前账号能进的全部空间。
  const workspacesQuery = useQuery({
    queryKey: ['workspaces'],
    queryFn: listWorkspaces,
    enabled: authed,
    staleTime: 60_000,
  })
  const workspaces = workspacesQuery.data ?? []
  const activeWorkspaceId = currentWorkspaceId() ?? meQuery.data?.workspace_id ?? ''
  const workspaceName =
    workspaces.find(item => item.workspace_id === activeWorkspaceId)?.name ??
    meQuery.data?.workspace_name?.trim() ??
    '我的工作区'
  const accountLabel = meQuery.data?.email ?? '未登录'
  const identityInitial = workspaceName.trim().charAt(0).toUpperCase() || 'U'

  // 侧栏任务列表：有任务在跑时轮询，跑完自动停。节奏刻意比当前任务的
  // 轮询慢一半——它只负责一行状态文字，没必要跟着 5 秒一跳。
  // 无实时推送可用时才轮询；标签页在后台时挂起，切回前台由 React Query 补取。
  const jobsQuery = useQuery({
    queryKey: ['jobs'],
    queryFn: listJobs,
    enabled: authed,
    refetchInterval: query => {
      if (isMockApi) return false
      return (query.state.data ?? []).some(job => isLiveStatus(job.status))
        ? shouldPoll(POLL_INTERVAL.jobList)
        : false
    },
    refetchIntervalInBackground: false,
  })
  const jobs = jobsQuery.data ?? []

  // 当前任务 id 从地址推断，供侧栏高亮用。
  const activeJobId = React.useMemo(() => {
    const match = /^\/(?:t|runs)\/([^/?#]+)/.exec(location.pathname)
    return match ? decodeURIComponent(match[1]) : null
  }, [location.pathname])

  const inWorkspace = location.pathname.startsWith('/t/')

  React.useEffect(() => {
    if (window.innerWidth > 1024) setRailOpen(false)
  }, [location.pathname])

  React.useEffect(() => {
    const onResize = () => {
      if (window.innerWidth > 1024) setRailOpen(false)
    }
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  // 任务工作台里的汉堡按钮通过事件请求开合：它不在外壳组件树内，
  // 直接改 DOM 类名会绕过 React 状态，遮罩层就不会出现。
  React.useEffect(() => {
    const toggle = () => setRailOpen(value => !value)
    window.addEventListener('evidenceclass:toggle-rail', toggle)
    return () => window.removeEventListener('evidenceclass:toggle-rail', toggle)
  }, [])

  React.useEffect(() => {
    if (!accountOpen) return
    const close = () => setAccountOpen(false)
    window.addEventListener('click', close)
    return () => window.removeEventListener('click', close)
  }, [accountOpen])

  const isDark = theme
    ? theme === 'dark'
    : typeof window !== 'undefined' &&
      window.matchMedia('(prefers-color-scheme: dark)').matches

  const toggleTheme = () => {
    const next: 'dark' | 'light' = isDark ? 'light' : 'dark'
    window.localStorage.setItem('evidenceclass.theme', next)
    setTheme(next)
  }

  // 令牌被后端拒绝时（换密钥 / 换库 / 工作区被删）统一回到登录页，
  // 而不是让每个按钮都静默失败。
  React.useEffect(() => {
    const onUnauthorized = () => navigate('/login', { replace: true })
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized)
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized)
  }, [navigate])

  if (!authed) return <Navigate to="/login" replace />

  const logout = () => {
    // 先清本地会话（含工作区相关的游标与缓存键），再清内存里的查询缓存，
    // 最后硬跳登录页——软跳转会把上一个账号的组件状态留在内存里。
    clearSession()
    queryClient.clear()
    setAccountOpen(false)
    if (isMockApi) {
      navigate('/login')
      return
    }
    window.location.assign('/login')
  }

  const switchWorkspace = (workspaceId: string) => {
    if (workspaceId === activeWorkspaceId) {
      setAccountOpen(false)
      return
    }
    setCurrentWorkspace(workspaceId)
    // 换了工作空间就该重新取数：任务列表、成员、策略全部按工作空间隔离。
    resetWorkspaceScopedState()
    queryClient.clear()
    setAccountOpen(false)
    navigate('/jobs')
  }

  const submitWorkspace = async () => {
    const name = workspaceDraft.trim()
    if (!name) {
      setMenuMessage('请填写工作空间名称')
      return
    }
    setWorkspacePending(true)
    setMenuMessage('')
    try {
      const created = await createWorkspace(name)
      await workspacesQuery.refetch()
      setCreatingWorkspace(false)
      switchWorkspace(created.workspace_id)
    } catch (error) {
      setMenuMessage(error instanceof Error ? error.message : '创建失败')
    } finally {
      setWorkspacePending(false)
    }
  }

  return (
    <div className={railOpen ? 'agent-shell rail-open' : 'agent-shell'}>
      <aside className="agent-rail">
        <div className="agent-rail-head">
          <BrandMark size={30} />
          <span className="agent-rail-brand">
            <b>灵眸智课</b>
            <small>EvidenceClass Agent</small>
          </span>
        </div>

        <Link className="agent-cta" to="/chat">
          <IconNew size={16} />
          对话式工作台
        </Link>

        <Link className="agent-cta agent-cta--ghost" to="/new">
          <IconNew size={16} />
          表单式新建
        </Link>

        <div className="agent-rail-label">
          <span>任务</span>
          <span className="agent-rail-label-actions">
            <button
              aria-label="刷新任务列表"
              onClick={() => jobsQuery.refetch()}
              title="刷新"
            >
              <IconRefresh size={13} />
            </button>
            <Link to="/jobs" className="agent-rail-link">
              全部
            </Link>
          </span>
        </div>

        <div className="agent-rail-scroll">
          {jobs.length === 0 ? (
            <p className="agent-rail-empty">
              {jobsQuery.isLoading
                ? '正在载入任务…'
                : '还没有任务。点上面的「对话式工作台」或「表单式新建」开始。'}
            </p>
          ) : (
            jobs.slice(0, 20).map(job => (
              <button
                key={job.id}
                className={job.id === activeJobId ? 'agent-job is-active' : 'agent-job'}
                onClick={() => navigate(workspacePath(job.id, 'run'))}
                title={`${job.title}（${statusText[job.status]}）`}
                aria-current={job.id === activeJobId ? 'page' : undefined}
              >
                <span className={`agent-job-dot tone-${statusTone[job.status]}`} />
                <span className="agent-job-text">
                  <b>{job.title}</b>
                  <small>
                    {statusText[job.status]} · {modeText[job.mode]} · {relativeTime(job.createdAt)}
                  </small>
                </span>
                <IconChevronRight size={13} className="agent-job-caret" />
              </button>
            ))
          )}
        </div>

        {/* 列表在滚动区里会被裁在边界上；给一条固定的出口，用户知道「还有更多」。 */}
        <Link to="/jobs" className="agent-rail-more">
          查看全部任务
          <IconChevronRight size={13} />
        </Link>

        <div className="agent-rail-foot">
          {toolItems.map(item => {
            const Icon = item.icon
            const active = location.pathname.startsWith(item.to)
            return (
              <Link
                key={item.to}
                to={item.to}
                className={active ? 'agent-tool is-active' : 'agent-tool'}
              >
                <Icon size={16} />
                {item.label}
              </Link>
            )
          })}

          {/* 主题切换放进工具区并给出文字标签：之前它是一枚孤立的方形图标按钮，
              既不知道是什么、也不知道会作用到哪。 */}
          <button
            type="button"
            className="agent-tool agent-tool--button"
            onClick={toggleTheme}
            aria-pressed={isDark}
          >
            {isDark ? <IconSun size={16} /> : <IconMoon size={16} />}
            {isDark ? '浅色模式' : '深色模式'}
          </button>

          <div className="agent-account-wrap">
            <button
              className={accountOpen ? 'agent-account is-open' : 'agent-account'}
              aria-expanded={accountOpen}
              aria-haspopup="menu"
              // 这一行原本长得像普通页脚，没人知道它能点。提示词 + 箭头一起用，
              // 让「换工作空间 / 退出登录」在这里是可发现的。
              title="账号与工作空间：切换、新建或退出登录"
              onClick={event => {
                event.stopPropagation()
                setAccountOpen(value => !value)
              }}
            >
              <span className="agent-avatar">{identityInitial}</span>
              <span className="agent-account-text">
                <b>{workspaceName}</b>
                <small>{accountLabel}</small>
              </span>
              <span className="agent-account-caret" aria-hidden="true">
                <IconChevronDown size={14} />
              </span>
            </button>
            {accountOpen && (
              <div
                className="popover agent-menu"
                style={{ left: 10, right: 10, bottom: '100%' }}
                onClick={event => event.stopPropagation()}
              >
                <div className="agent-menu-head">
                  <b>{accountLabel}</b>
                  <small>已登录</small>
                </div>

                <div className="agent-menu-label">工作空间</div>
                <div className="agent-menu-list">
                  {workspaces.map(item => (
                    <button
                      key={item.workspace_id}
                      className={
                        item.workspace_id === activeWorkspaceId
                          ? 'agent-menu-item is-active'
                          : 'agent-menu-item'
                      }
                      onClick={() => switchWorkspace(item.workspace_id)}
                    >
                      <span className="agent-menu-item-main">
                        <b>{item.name}</b>
                        <small>{roleText(item.role)}</small>
                      </span>
                      {item.workspace_id === activeWorkspaceId && (
                        <IconCheck size={14} />
                      )}
                    </button>
                  ))}
                </div>

                {creatingWorkspace ? (
                  <form
                    className="agent-menu-create"
                    onSubmit={event => {
                      event.preventDefault()
                      void submitWorkspace()
                    }}
                  >
                    <input
                      autoFocus
                      value={workspaceDraft}
                      maxLength={160}
                      placeholder="新工作空间名称"
                      onChange={event => setWorkspaceDraft(event.target.value)}
                    />
                    <button type="submit" className="text-button" disabled={workspacePending}>
                      {workspacePending ? '创建中…' : '创建'}
                    </button>
                  </form>
                ) : (
                  <button
                    className="text-button"
                    onClick={() => {
                      setCreatingWorkspace(true)
                      setWorkspaceDraft('')
                      setMenuMessage('')
                    }}
                  >
                    <IconNew size={14} />
                    新建工作空间
                  </button>
                )}

                {menuMessage && <p className="agent-menu-message">{menuMessage}</p>}

                <button className="text-button danger" onClick={logout}>
                  退出登录
                </button>
              </div>
            )}
          </div>
        </div>
      </aside>

      {railOpen && (
        <div
          className="agent-overlay"
          aria-hidden="true"
          onClick={() => setRailOpen(false)}
        />
      )}

      <main className="agent-main">
        {!inWorkspace && (
          <div className="agent-toolbar">
            <button
              className="agent-icon-button agent-menu-button"
              aria-label="切换导航"
              aria-expanded={railOpen}
              onClick={() => setRailOpen(value => !value)}
            >
              <IconMenu />
            </button>
          </div>
        )}
        <Outlet />
      </main>
    </div>
  )
}

/** 角色代码 → 中文说明，界面上不出现 OWNER/VIEWER 这种原始枚举。 */
function roleText(role: string): string {
  const table: Record<string, string> = {
    OWNER: '所有者',
    ANALYST: '分析员',
    REVIEWER: '复核员',
    VIEWER: '只读',
  }
  return table[role.toUpperCase()] ?? role
}
