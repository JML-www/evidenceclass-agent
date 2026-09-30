import React from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { confirmPasswordReset, requestPasswordReset } from '../api/client'
import { IconArrowRight, IconCheck, IconLock } from '../components/icons'
import { AuthLayout } from './AuthLayout'

const MIN_PASSWORD = 8

/**
 * 忘记密码：两步式（申请验证码 → 设置新密码）。
 *
 * 后端对「邮箱是否注册过」始终返回同样的 202，所以这里不能提示「该邮箱不存在」，
 * 否则界面就把后端刻意堵上的账号探测口又开回来了。
 *
 * 本地零依赖模式没有邮件服务，后端会把验证码写进服务端日志；若开启了
 * ``EVIDENCECLASS_EXPOSE_RESET_CODE``，它也会随响应返回，界面直接显示出来。
 */
export function ForgotPasswordPage() {
  const navigate = useNavigate()
  const [step, setStep] = React.useState<'request' | 'confirm'>('request')
  const [email, setEmail] = React.useState('')
  const [code, setCode] = React.useState('')
  const [password, setPassword] = React.useState('')
  const [confirm, setConfirm] = React.useState('')
  const [hint, setHint] = React.useState('')
  const [error, setError] = React.useState('')
  const [pending, setPending] = React.useState(false)

  const submitRequest = async (event: React.FormEvent) => {
    event.preventDefault()
    setPending(true)
    setError('')
    setHint('')
    try {
      const result = await requestPasswordReset(email.trim())
      const minutes = Math.max(1, Math.round(result.expires_in_seconds / 60))
      if (result.delivery === 'local' && result.code) {
        setHint(
          `验证码：${result.code}（本地模式直接给出，${minutes} 分钟内有效）。请填入下方并使用。`,
        )
      } else {
        setHint(
          `如果该邮箱已注册，验证码已生成（${minutes} 分钟内有效）。请查看运行后端服务的终端窗口。`,
        )
      }
      setStep('confirm')
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : '申请失败')
    } finally {
      setPending(false)
    }
  }

  const submitConfirm = async (event: React.FormEvent) => {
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
    setPending(true)
    try {
      await confirmPasswordReset(email.trim(), code.trim(), password)
      navigate('/login', { state: { email: email.trim(), reset: true } })
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : '重置失败')
    } finally {
      setPending(false)
    }
  }

  return (
    <AuthLayout>
      <header className="auth-card__head">
        <h1>重置密码</h1>
        <p>
          {step === 'request'
            ? '填写注册时使用的邮箱，我们会生成一次性验证码。'
            : '输入验证码并设置新密码。'}
        </p>
      </header>

      {hint && (
        <div className="auth-notice" role="status">
          {hint}
        </div>
      )}

      {step === 'request' ? (
        <form className="auth-form" onSubmit={submitRequest}>
          <label className="field-label" htmlFor="reset-email">
            邮箱
          </label>
          <input
            id="reset-email"
            type="email"
            required
            autoFocus
            value={email}
            onChange={event => setEmail(event.target.value)}
            autoComplete="email"
            placeholder="you@example.com"
          />
          {error && (
            <div className="form-error" role="alert">
              {error}
            </div>
          )}
          <button className="primary-button auth-submit" type="submit" disabled={pending}>
            {pending ? (
              '生成中…'
            ) : (
              <>
                获取验证码
                <IconArrowRight size={16} />
              </>
            )}
          </button>
        </form>
      ) : (
        <form className="auth-form" onSubmit={submitConfirm}>
          <label className="field-label" htmlFor="reset-code">
            验证码
          </label>
          <input
            id="reset-code"
            required
            autoFocus
            inputMode="numeric"
            value={code}
            onChange={event => setCode(event.target.value)}
            placeholder="6 位数字"
          />
          <label className="field-label" htmlFor="reset-password">
            新密码
          </label>
          <input
            id="reset-password"
            type="password"
            required
            minLength={MIN_PASSWORD}
            value={password}
            onChange={event => setPassword(event.target.value)}
            autoComplete="new-password"
            placeholder={`至少 ${MIN_PASSWORD} 位`}
          />
          <label className="field-label" htmlFor="reset-confirm">
            确认新密码
          </label>
          <input
            id="reset-confirm"
            type="password"
            required
            value={confirm}
            onChange={event => setConfirm(event.target.value)}
            autoComplete="new-password"
            placeholder="再次输入新密码"
          />
          {error && (
            <div className="form-error" role="alert">
              {error}
            </div>
          )}
          <button className="primary-button auth-submit" type="submit" disabled={pending}>
            {pending ? (
              '提交中…'
            ) : (
              <>
                设置新密码
                <IconCheck size={16} />
              </>
            )}
          </button>
          <button
            type="button"
            className="text-button"
            onClick={() => {
              setStep('request')
              setError('')
              setHint('')
            }}
          >
            重新获取验证码
          </button>
        </form>
      )}

      <p className="auth-alt">
        想起来了？
        <Link to="/login">返回登录</Link>
      </p>

      <div className="auth-foot">
        <span className="inline">
          <IconLock size={14} />
          验证码一次性有效，重置后旧密码立即失效
        </span>
      </div>
    </AuthLayout>
  )
}
