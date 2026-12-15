import type { ReactElement } from 'react'
import { Navigate, Route, Routes, useLocation, useParams, useSearchParams } from 'react-router-dom'
import { AppShell } from '../app/AppShell'
import { AuthPage } from '../app/AuthPage'
import { ForgotPasswordPage } from '../app/ForgotPasswordPage'
import { LandingPage } from '../app/LandingPage'
import { RegisterPage } from '../app/RegisterPage'
import { TaskWorkspace } from '../app/TaskWorkspace'
import { ChatPage } from '../features/chat/ChatPage'
import { JobsPage } from '../features/jobs/JobsPage'
import { NewAnalysisPage } from '../features/analysis/NewAnalysisPage'
import { RunPage } from '../features/run/RunPage'
import { EvidencePage } from '../features/evidence/EvidencePage'
import { ReviewPage } from '../features/review/ReviewPage'
import { ResultsPage } from '../features/results/ResultsPage'
import { KnowledgePage } from '../features/knowledge/KnowledgePage'
import { EvaluationPage } from '../features/evaluation/EvaluationPage'
import { SettingsPage } from '../features/settings/SettingsPage'
import { workspacePath } from '../lib/constants'

/** /t/:jobId 没有指定页签时，默认落到运行轨迹。 */
function TaskIndexRedirect() {
  const { jobId } = useParams()
  return <Navigate to={workspacePath(jobId ?? '', 'run')} replace />
}

/**
 * 旧地址兼容。
 *
 * 站内还有若干处历史链接（结论里的证据引用、执行完成后的跳转等）指向
 * /runs/:id、/results?job_id=… 这类地址。这里把它们统一收敛到任务工作台的
 * 对应页签，既不改动那些调用点，也不会留下两套并行的页面。
 */
function LegacyRunRedirect() {
  const { jobId } = useParams()
  const location = useLocation()
  // 保留 state：新建分析提交后靠 fromSubmit 触发"完成后自动打开报告"。
  return (
    <Navigate
      to={workspacePath(jobId ?? '', 'run')}
      replace
      state={location.state as unknown}
    />
  )
}

function LegacyJobRoute({ tab, page }: { tab: string; page: ReactElement }) {
  const [params] = useSearchParams()
  const jobId = params.get('job_id')
  // 带 job_id 的深链接（结论里的证据引用等）收进任务工作台；
  // 不带 job_id 时保留独立页面，老书签与既有用例仍然可用。
  if (jobId) return <Navigate to={workspacePath(jobId, tab)} replace />
  return page
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<AuthPage />} />
      <Route path="/register" element={<RegisterPage />} />
      <Route path="/forgot-password" element={<ForgotPasswordPage />} />

      {/* 对话式工作台：自带三栏布局，不套 AppShell，避免出现双侧重栏 */}
      <Route path="/chat" element={<ChatPage />} />

      <Route element={<AppShell />}>
        <Route path="/" element={<LandingPage />} />
        <Route path="/new" element={<NewAnalysisPage />} />
        <Route path="/jobs" element={<JobsPage />} />

        {/* 任务工作台：一个任务的全部视图，靠页签切换 */}
        <Route path="/t/:jobId" element={<TaskWorkspace />}>
          <Route index element={<TaskIndexRedirect />} />
          <Route path="run" element={<RunPage />} />
          <Route path="evidence" element={<EvidencePage />} />
          <Route path="reviews" element={<ReviewPage />} />
          <Route path="results" element={<ResultsPage />} />
        </Route>

        {/* 工具区：不绑定具体任务 */}
        <Route path="/knowledge" element={<KnowledgePage />} />
        <Route path="/evaluation" element={<EvaluationPage />} />
        <Route path="/settings" element={<SettingsPage />} />

        {/* 历史地址 */}
        <Route path="/runs" element={<Navigate to="/" replace />} />
        <Route path="/runs/:jobId" element={<LegacyRunRedirect />} />
        <Route
          path="/evidence"
          element={<LegacyJobRoute tab="evidence" page={<EvidencePage />} />}
        />
        <Route
          path="/results"
          element={<LegacyJobRoute tab="results" page={<ResultsPage />} />}
        />
        <Route
          path="/reviews"
          element={<LegacyJobRoute tab="reviews" page={<ReviewPage />} />}
        />

        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  )
}
