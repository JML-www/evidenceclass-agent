import { defineConfig, devices } from '@playwright/test'

// Playwright 浏览器默认下载到系统盘（%LOCALAPPDATA%\ms-playwright）。本项目把它
// 固定在 E 盘，避免占用 C 盘空间；若外部已设置该变量则尊重外部设置。
process.env.PLAYWRIGHT_BROWSERS_PATH ??= 'E:/Data/DevData/ms-playwright'

export default defineConfig({
  testDir: './tests/e2e',
  fullyParallel: false,
  reporter: [['list'], ['html', { outputFolder: 'playwright-report', open: 'never' }]],
  // Keep the base URL aligned with the Vite dev server started below.  The
  // previous 4173 value pointed at Vite's preview default while the test
  // runner starts `vite` on 5173, so every `page.goto` failed before a test
  // could exercise the product.
  use: { baseURL: 'http://127.0.0.1:5173', trace: 'retain-on-failure' },
  // 直接调 node 跑 vite，不经 npm：npm 在某些环境（例如未进 PATH 的终端、
  // 沙箱）里不可用，webServer 会一直等到超时，表现为"测试卡住"。
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5173',
    port: 5173,
    reuseExistingServer: true,
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }]
})
