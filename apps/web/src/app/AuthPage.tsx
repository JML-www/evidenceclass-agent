import React from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { isMockApi, login, resetWorkspaceScopedState } from '../api/client'
import { IconArrowRight, IconLock, IconShield } from '../components/icons'
import { AuthLayout } from './AuthLayout'

type RegisteredState = { email?: string; registered?: boolean; reset?: boolean } | null

export function AuthPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const preset = (location.state ?? null) as RegisteredState
  const [email, setEmail] = React.useState(preset?.email ?? '')
  const [password, setPassword] = React.useState('')
  const [error, setError] = React.useState('')
  const [pending, setPending] = React.useState(false)

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    setPending(true)
    setError('')
    try {
      const result = await login(email, password)
      // 换账号必须先丢掉上一个工作区的会话缓存，否则会带着旧的工作区 id 发请求。
      resetWorkspaceScopedState()
      window.localStorage.setItem('evidenceclass.access_token', result.access_token)
      if (result.workspace_id) {
        window.localStorage.setItem('evidenceclass.workspace_id', result.workspace_id)
      } else {
        window.localStorage.removeItem('evidenceclass.workspace_id')
      }
      navigate('/jobs')
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : '登录失败')
    } finally {
      setPending(false)
    }
  }

  return (
    <AuthLayout>
      <header className="auth-card__head">
        <h1>登录</h1>
        <p>欢迎回来，继续你的课堂分析工作台。</p>
      </header>

      {preset?.registered && (
        <div className="auth-notice" role="status">
          账号已创建，请使用刚设置的密码登录。
        </div>
      )}

      {preset?.reset && (
        <div className="auth-notice" role="status">
          密码已重置，请用新密码登录。
        </div>
      )}

      <form className="auth-form" onSubmit={submit}>
        <label className="field-label" htmlFor="login-email">
          邮箱
        </label>
        <input
          id="login-email"
          type="email"
          required
          autoFocus={Boolean(preset?.registered)}
          value={email}
          onChange={event => setEmail(event.target.value)}
          autoComplete="email"
          placeholder="you@example.com"
        />

        <label className="field-label" htmlFor="login-password">
          密码
        </label>
        <input
          id="login-password"
          type="password"
          required
          value={password}
          onChange={event => setPassword(event.target.value)}
          autoComplete="current-password"
          placeholder="请输入密码"
        />

        {error && (
          <div className="form-error" role="alert">
            {error}
          </div>
        )}

        <button className="primary-button auth-submit" type="submit" disabled={pending}>
          {pending ? (
            '登录中…'
          ) : (
            <>
              登录
              <IconArrowRight size={16} />
            </>
          )}
        </button>

        <p className="auth-alt" style={{ marginTop: 4 }}>
          <Link to="/forgot-password">忘记密码？</Link>
        </p>
      </form>

      <p className="auth-alt">
        还没有账号？
        <Link to="/register">创建一个工作区</Link>
      </p>

      <div className="auth-foot">
        <span className="inline">
          {isMockApi ? <IconShield size={14} /> : <IconLock size={14} />}
          {isMockApi ? '当前为 Mock 模式，可直接进入' : '凭据仅用于本工作区鉴权'}
        </span>
      </div>
    </AuthLayout>
  )
}
