import React from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { BrowserRouter } from 'react-router-dom'
import { AppRoutes } from '../routes'
import { ToastProvider } from '../components/Toast'

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: 1, staleTime: 15_000 } },
})

/**
 * 在最外层应用已保存的主题。
 *
 * 登录/注册页不在 AppShell 之内，主题若只在 AppShell 里设置，用户退出登录后
 * 回到登录页就会丢回系统偏好。这里统一兜一次，让所有路由都跟随用户的选择。
 */
function useStoredTheme() {
  React.useEffect(() => {
    const stored = window.localStorage.getItem('evidenceclass.theme')
    if (stored === 'dark' || stored === 'light') {
      document.documentElement.setAttribute('data-theme', stored)
    } else {
      document.documentElement.removeAttribute('data-theme')
    }
  }, [])
}

export default function App() {
  useStoredTheme()
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <ToastProvider>
          <AppRoutes />
        </ToastProvider>
      </BrowserRouter>
    </QueryClientProvider>
  )
}
