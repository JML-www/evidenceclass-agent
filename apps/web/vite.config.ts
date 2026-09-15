import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

// 后端地址：开发时前端通过代理转发，既避免跨域，又让前端那份相对路径 /api/v1
// 真正打到 API 上。缺少这段代理时，请求会落到 Vite 自己（5173）而不是 API（8000），
// 于是登录、上传、问答会全部失败。
//
// 覆盖方式：在 apps/web/.env.local 里，或在 shell 里设
//   VITE_PROXY_TARGET=http://127.0.0.1:8011
// loadEnv 会同时读取 .env 文件与进程环境中的同名变量。
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '')
  const apiTarget = env.VITE_PROXY_TARGET || 'http://127.0.0.1:8000'

  return {
    plugins: [react()],
    server: {
      port: 5173,
      host: '127.0.0.1',
      proxy: {
        '/api': { target: apiTarget, changeOrigin: true },
        '/health': { target: apiTarget, changeOrigin: true },
        '/metrics': { target: apiTarget, changeOrigin: true },
      },
    },
    preview: { port: 4173, host: '127.0.0.1' },
  }
})
