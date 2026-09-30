import React from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { register, resetWorkspaceScopedState } from '../api/client'
import { IconArrowRight, IconCheck, IconShield } from '../components/icons'
import { AuthLayout } from './AuthLayout'

const MIN_PASSWORD = 8

const RULES = [
  { test: (value: string) => value.length >= MIN_PASSWORD, label: `至少 ${MIN_PASSWORD} 位` },
  { test: (value: string) => /[A-Za-z]/.test(value), label: '包含字母' },
  { test: (value: string) => /\d/.test(value), label: '包含数字' },
]

export function RegisterPage() {
  const navigate = useNavigate()
  const [email, setEmail] = React.useState('')
  const [password, setPassword] = React.useState('')
  const [confirm, setConfirm] = React.useState('')
  const [workspace, setWorkspace] = React.useState('')
  const [error, setError] = React.useState('')
  const [pending, setPending] = React.useState(false)

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    setError('')
    if (password.length < MIN_PASSWORD) {
      setError(`密码至少需要 ${MIN_PASSWORD} 位`)
      return
    }
    if (password !== confirm) {
      setError('两次输入的密码不一致')
      return
    }
    if (!workspace.trim()) {
      setError('请填写工作区名称')
      return
    }
    setPending(true)
    try {
      const result = await register(email, password, workspace.trim())
      // 注册接口直接返回令牌：让它自动登录，省掉「注册完再填一遍密码」。
      // 换账号场景下必须先丢掉上一个工作区的会话状态。
      resetWorkspaceScopedState()
      window.localStorage.setItem('evidenceclass.access_token', result.access_token)
      if (result.workspace_id) {
        window.localStorage.setItem('evidenceclass.workspace_id', result.workspace_id)
      }
      navigate('/jobs', { replace: true })
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : '注册失败')
    } finally {
      setPending(false)
    }
  }

  return (
    <AuthLayout>
      <header className="auth-card__head">
        <h1>创建账号</h1>
        <p>建立你的工作区，开始上传课堂素材并生成可核查证据。</p>
      </header>

      <form className="auth-form" onSubmit={submit}>
        <label className="field-label" htmlFor="register-email">
          邮箱
        </label>
        <input
          id="register-email"
          type="email"
          required
          autoFocus
          value={email}
          onChange={event => setEmail(event.target.value)}
          autoComplete="email"
          placeholder="you@example.com"
        />

        <label className="field-label" htmlFor="register-workspace">
          工作区名称
        </label>
        <input
          id="register-workspace"
          required
          maxLength={160}
          value={workspace}
          onChange={event => setWorkspace(event.target.value)}
          placeholder="例如：高一数学组"
        />

        <label className="field-label" htmlFor="register-password">
          密码
        </label>
        <input
          id="register-password"
          type="password"
          required
          minLength={MIN_PASSWORD}
          value={password}
          onChange={event => setPassword(event.target.value)}
          autoComplete="new-password"
          placeholder={`至少 ${MIN_PASSWORD} 位`}
        />
        <ul className="auth-rules">
          {RULES.map(rule => {
            const passed = rule.test(password)
            return (
              <li key={rule.label} className={passed ? 'passed' : undefined}>
                <IconCheck size={13} />
                {rule.label}
              </li>
            )
          })}
        </ul>

        <label className="field-label" htmlFor="register-confirm">
          确认密码
        </label>
        <input
          id="register-confirm"
          type="password"
          required
          value={confirm}
          onChange={event => setConfirm(event.target.value)}
          autoComplete="new-password"
          placeholder="再次输入密码"
        />
        {confirm.length > 0 && confirm !== password && (
          <p className="auth-hint">两次输入还不一致</p>
        )}

        {error && (
          <div className="form-error" role="alert">
            {error}
          </div>
        )}

        <button className="primary-button auth-submit" type="submit" disabled={pending}>
          {pending ? (
            '创建中…'
          ) : (
            <>
              创建账号
              <IconArrowRight size={16} />
            </>
          )}
        </button>
      </form>

      <p className="auth-alt">
        已经有账号了？
        <Link to="/login">直接登录</Link>
      </p>

      <div className="auth-foot">
        <span className="inline">
          <IconShield size={14} />
          媒体默认只保存在当前工作区，不做身份与情绪推断
        </span>
      </div>
    </AuthLayout>
  )
}
