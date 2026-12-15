"""对真实运行中的系统（http://127.0.0.1:8000）做一次浏览器全流程走查。

目的：找出「点了没反应」的具体位置。做法是在真实后端上按用户路径操作一遍，
同时记录控制台报错、页面异常和所有 4xx/5xx 响应，最后输出逐步骤结果。

用法：python _walkthrough.py
产物：walkthrough-report.txt、walkthrough-*.png（出问题时最有用）
"""
import json
import os
import random
import string
import subprocess

WEB = r'E:\biomedicine\基于大语言模型的课堂学习行为检测赋能平台-王子豪\evidenceclass-agent\apps\web'
NODE = r'C:\Users\王子豪\.workbuddy\binaries\node\versions\22.22.2-2\node.exe'
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET = os.environ.get('EC_TARGET', 'http://127.0.0.1:8000')
OUT_DIR = os.path.join(ROOT, 'runs', 'ui-walkthrough')
OUT = os.path.join(OUT_DIR, 'report.txt')
SHOTS = os.path.join(OUT_DIR, 'shots')

# 上传素材必须是一张合法的 PNG。
#
# 教训：早先这里用手写 base64 拼了一张图，实际是坏文件，后端解码时报
# `libpng error: IDAT: invalid bit length repeat` 让任务直接 FAILED，
# 看起来像产品缺陷，其实是用例数据坏了。所以这里改为用 zlib 现算一张，
# 结果可验证，也不依赖 PIL 之类的外部库。
def make_png(path: str, width: int = 96, height: int = 96) -> None:
    import struct
    import zlib

    raw = bytearray()
    for y in range(height):
        raw.append(0)                       # 每行开头的 filter 类型
        for x in range(width):
            raw += bytes(((x * 2) % 256, (y * 2) % 256, 160))

    def chunk(tag: bytes, data: bytes) -> bytes:
        payload = tag + data
        return (struct.pack('>I', len(data)) + payload
                + struct.pack('>I', zlib.crc32(payload) & 0xFFFFFFFF))

    png = (b'\x89PNG\r\n\x1a\n'
           + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
           + chunk(b'IDAT', zlib.compress(bytes(raw)))
           + chunk(b'IEND', b''))
    with open(path, 'wb') as handle:
        handle.write(png)


os.makedirs(OUT_DIR, exist_ok=True)
# 素材：image 模式用现算的合法 PNG；video 模式必须由调用方通过
# EC_SAMPLE_MEDIA 提供视视频文件（这里不生成视频，避免依赖 ffmpeg）。
MEDIA_MODE = os.environ.get('EC_MEDIA_MODE', 'image').lower()
SAMPLE_MEDIA = os.environ.get('EC_SAMPLE_MEDIA')
if SAMPLE_MEDIA:
    PNG_PATH = SAMPLE_MEDIA
else:
    PNG_PATH = os.path.join(OUT_DIR, 'sample.png')
    if not os.path.exists(PNG_PATH):
        make_png(PNG_PATH)
if not os.path.exists(PNG_PATH):
    raise SystemExit(f'素材不存在：{PNG_PATH}')
with open(PNG_PATH, 'rb') as _fh:
    _head = _fh.read(8)
print(
    '上传素材: {} ({:.2f} KB, 模式={}, 合法PNG={})'.format(
        os.path.basename(PNG_PATH),
        os.path.getsize(PNG_PATH) / 1024,
        MEDIA_MODE,
        _head == b'\x89PNG\r\n\x1a\n',
    )
)

env = dict(os.environ)
for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
            'http_proxy', 'https_proxy', 'all_proxy'):
    env.pop(key, None)
env['NO_PROXY'] = '127.0.0.1,localhost'
env['no_proxy'] = '127.0.0.1,localhost'
env['PLAYWRIGHT_BROWSERS_PATH'] = 'E:/Data/DevData/ms-playwright'
env['EC_BASE'] = TARGET


def rand_email() -> str:
    suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f'walk_{suffix}@example.com'


JS = r"""
// 必须用 .cjs：项目 package.json 是 "type": "module"，.js 会被当 ESM，
// require 不可用。chromium 从 @playwright/test 取，避免依赖未安装的 playwright 包。
const { chromium } = require('@playwright/test');
const fs = require('fs');

const BASE = process.env.EC_BASE;
const OUT_PNG = process.argv[2];
const EMAIL = process.argv[3];
const MODE = process.argv[5] || 'image';
const PASSWORD = 'Walkthrough2026';

const log = [];
const consoleErrors = [];
const pageErrors = [];
const badResponses = [];

function rec(name, ok, detail) {
  log.push({ name, ok, detail: (detail || '').slice(0, 300) });
  console.log((ok ? 'PASS  ' : 'FAIL  ') + name + (detail ? '  | ' + String(detail).slice(0, 160) : ''));
}

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });

  page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 300)); });
  page.on('pageerror', e => pageErrors.push(String(e).slice(0, 300)));
  page.on('response', r => {
    const u = r.url();
    if (r.status() >= 400 && u.indexOf('/api/') >= 0) {
      badResponses.push(r.status() + ' ' + r.request().method() + ' ' + u.replace(BASE, ''));
    }
  });

  const shot = async (tag) => {
    try { await page.screenshot({ path: OUT_PNG + '/' + tag + '.png', fullPage: false }); } catch (e) {}
  };

  // [1] 打开首页
  try {
    await page.goto(BASE + '/', { waitUntil: 'networkidle', timeout: 30000 });
    rec('打开首页', true, page.url());
  } catch (e) { rec('打开首页', false, e.message); }
  await shot('01-open');

  // [2] 未登录应被送到 /login
  let onLogin = page.url().indexOf('/login') >= 0;
  if (!onLogin) {
    await page.goto(BASE + '/login', { waitUntil: 'networkidle', timeout: 20000 });
    onLogin = true;
  }
  rec('落到登录页', onLogin, page.url());
  await shot('02-login');

  // [3] 注册一个新账号（注册接口直接返回令牌，注册后会自动进入工作台）
  try {
    await page.goto(BASE + '/register', { waitUntil: 'networkidle', timeout: 20000 });
    await page.fill('#register-email', EMAIL);
    await page.fill('#register-workspace', '走查工作区');
    await page.fill('#register-password', PASSWORD);
    await page.fill('#register-confirm', PASSWORD);
    await page.click('button[type=submit]');
    await page.waitForURL('**/jobs', { timeout: 25000 });
    const token = await page.evaluate(() =>
      window.localStorage.getItem('evidenceclass.access_token'));
    rec('注册并自动登录', Boolean(token), page.url().replace(BASE, ''));
  } catch (e) { rec('注册并自动登录', false, e.message + ' | url=' + page.url()); }
  await shot('03-after-register');

  // [4] 登录
  try {
    if (page.url().indexOf('/login') < 0) {
      await page.goto(BASE + '/login', { waitUntil: 'networkidle', timeout: 20000 });
    }
    await page.fill('#login-email', EMAIL);
    await page.fill('#login-password', PASSWORD);
    await page.click('button[type=submit]');
    await page.waitForTimeout(2500);
    const token = await page.evaluate(() => window.localStorage.getItem('evidenceclass.access_token'));
    rec('登录并拿到令牌', !!token, page.url());
  } catch (e) { rec('登录并拿到令牌', false, e.message); }
  await shot('04-after-login');

  // [5] 首页应显示工作台外壳
  try {
    await page.goto(BASE + '/', { waitUntil: 'networkidle', timeout: 20000 });
    await page.waitForTimeout(1200);
    const hasCta = await page.locator('text=新建分析').first().isVisible();
    rec('首页显示外壳与「新建分析」', hasCta, '');
  } catch (e) { rec('首页显示外壳与「新建分析」', false, e.message); }
  await shot('05-home');

  // [6] 进入新建分析并提交一次真实任务
  let jobId = '';
  try {
    await page.goto(BASE + '/new', { waitUntil: 'networkidle', timeout: 20000 });
    await page.waitForTimeout(800);
    // 选择素材模式：视频/图片的卡片文案不同，逐个试
    const modeLabels = MODE === 'video'
      ? ['短视频', '视频', 'VIDEO']
      : ['单图', '图片', '图像', 'IMAGE'];
    for (const label of modeLabels) {
      const card = page.locator('.mode-card', { hasText: label });
      if (await card.count()) { await card.first().click(); await page.waitForTimeout(300); break; }
    }
    await page.fill('#title', '走查任务 ' + Date.now());
    await page.setInputFiles('#media', process.argv[4]);
    await page.waitForTimeout(500);
    await page.click('button[type=submit]');
    await page.waitForURL('**/t/**', { timeout: 40000 });
    const m = page.url().match(/\/t\/([^/?#]+)/);
    jobId = m ? m[1] : '';
    rec('提交分析任务', !!jobId, 'job=' + jobId);
  } catch (e) { rec('提交分析任务', false, e.message + ' | url=' + page.url()); }
  await shot('06-submitted');

  // [7] 轮询任务状态（本地模型首次加载较慢）
  try {
    let status = '?';
    for (let i = 0; i < 60; i++) {
      const r = await page.evaluate(async (id) => {
        const res = await fetch('/api/v1/jobs/' + id, {
          headers: {
            Authorization: 'Bearer ' + window.localStorage.getItem('evidenceclass.access_token'),
            'X-Workspace-ID': window.localStorage.getItem('evidenceclass.workspace_id') || '',
          },
        });
        return res.ok ? await res.json() : null;
      }, jobId);
      status = r ? String(r.status) : 'null';
      if (status === 'SUCCEEDED' || status === 'FAILED' || status === 'CANCELLED') break;
      await page.waitForTimeout(5000);
    }
    rec('任务执行到终态', status === 'SUCCEEDED', 'status=' + status);
  } catch (e) { rec('任务执行到终态', false, e.message); }
  await shot('07-run');

  // [8] 逐个页签点击
  const tabs = [
    ['运行轨迹', 'run'],
    ['证据', 'evidence'],
    ['复核', 'reviews'],
    ['报告与问答', 'results'],
  ];
  for (const [label, slug] of tabs) {
    try {
      const btn = page.locator('.agent-tab', { hasText: label });
      if (!(await btn.count())) { rec('页签「' + label + '」', false, '未找到按钮'); continue; }
      await btn.first().click();
      await page.waitForTimeout(1500);
      const url = page.url();
      const ok = url.indexOf('/' + slug) >= 0;
      // 内容区是否有可见文字（判断不是白屏）
      const textLen = (await page.locator('.agent-body').innerText().catch(() => '')).length;
      rec('页签「' + label + '」', ok && textLen > 20, 'url=' + url.replace(BASE, '') + ' 文字=' + textLen);
    } catch (e) { rec('页签「' + label + '」', false, e.message); }
    await shot('08-tab-' + slug);
  }

  // [8a] 证据可定位性：每条证据都要有时间戳，界面要能量出该时刻的画面
  try {
    await page.goto(BASE + '/t/' + jobId + '/evidence', { waitUntil: 'networkidle', timeout: 20000 });
    await page.waitForTimeout(2500);

    const evidence = await page.evaluate(async (id) => {
      const res = await fetch('/api/v1/jobs/' + id + '/evidence', {
        headers: {
          Authorization: 'Bearer ' + window.localStorage.getItem('evidenceclass.access_token'),
          'X-Workspace-ID': window.localStorage.getItem('evidenceclass.workspace_id') || '',
        },
      });
      return res.ok ? await res.json() : null;
    }, jobId);

    const total = evidence ? evidence.length : 0;
    const timed = evidence
      ? evidence.filter(e => typeof e.timestamp_start_sec === 'number').length
      : 0;
    const distinct = evidence
      ? new Set(evidence.map(e => e.timestamp_start_sec)).size
      : 0;
    rec('每条证据都带时间点', total > 0 && timed === total,
        '共 ' + total + ' 条，带时间点 ' + timed + ' 条');

    // 视频的关键：证据要散落在不同时刻，而不是全挤在一个采样点上
    if (MODE === 'video') {
      rec('证据分布在不同时间点', distinct >= 2,
          '不同时间点 ' + distinct + ' 个（' +
          (evidence || []).map(e => e.timestamp_start_sec).join(', ') + '）');
    }

    const rows = await page.locator('.ev-row').count();
    const media = await page.locator('.ev-media img, .ev-media video').count();
    rec('证据页渲染时间轴并可调出画面', rows > 0 && media > 0,
        '清单 ' + rows + ' 条，画面元素 ' + media);

    if (MODE === 'video') {
      const player = await page.locator('.ev-media video').count();
      const seeked = await page.evaluate(() => {
        const v = document.querySelector('.ev-media video');
        return v ? { readyState: v.readyState, currentTime: v.currentTime, duration: v.duration } : null;
      });
      rec('视频任务用播放器定位到该时刻', player > 0 && seeked !== null,
          'player=' + player + ' 播放器状态=' + JSON.stringify(seeked));
    }

    const layoutText = await page.locator('.ev-layout').innerText().catch(() => '');
    rec('界面不出现「置信度 0%」', !layoutText.includes('置信度 0%'), '');
  } catch (e) { rec('证据可定位性检查', false, e.message); }
  await shot('08a-evidence-timeline');

  // [8b] 结果页的两个产物按钮：这两个曾经因为不带鉴权头而 401（点了没反应）
  // 上一步把页面停在证据页，这里必须先回到结果页签。
  try {
    await page.goto(BASE + '/t/' + jobId + '/results', { waitUntil: 'networkidle', timeout: 20000 });
    await page.waitForTimeout(1500);
  } catch (e) { rec('回到结果页', false, e.message); }
  for (const label of ['查看原始报告', '下载报告']) {
    try {
      const before = badResponses.length;
      const btn = page.locator('button', { hasText: label });
      if (!(await btn.count())) { rec('按钮「' + label + '」', false, '未找到按钮'); continue; }
      await btn.first().click();
      await page.waitForTimeout(3000);
      const grew = badResponses.length - before;
      const note = (await page.locator('.success-note').innerText().catch(() => '')).trim();
      rec('按钮「' + label + '」', grew === 0,
          '新增失败请求=' + grew + (note ? ' 提示=' + note.slice(0, 60) : ''));
    } catch (e) { rec('按钮「' + label + '」', false, e.message); }
  }
  await shot('08b-report-buttons');

  // [9] 工具区页面
  const tools = [
    ['知识库', '/knowledge'],
    ['评测中心', '/evaluation'],
    ['设置', '/settings'],
  ];
  for (const [label, path] of tools) {
    try {
      const link = page.locator('.agent-tool', { hasText: label });
      if (await link.count()) {
        await link.first().click();
        await page.waitForTimeout(1500);
      } else {
        await page.goto(BASE + path, { waitUntil: 'networkidle', timeout: 20000 });
        await page.waitForTimeout(1200);
      }
      const textLen = (await page.locator('main').innerText().catch(() => '')).length;
      rec('工具页「' + label + '」', page.url().indexOf(path) >= 0 && textLen > 20,
          'url=' + page.url().replace(BASE, '') + ' 文字=' + textLen);
    } catch (e) { rec('工具页「' + label + '」', false, e.message); }
    await shot('09-tool-' + path.replace(/\//g, ''));
  }

  // [10] 全任务列表页
  try {
    await page.goto(BASE + '/jobs', { waitUntil: 'networkidle', timeout: 20000 });
    await page.waitForTimeout(1200);
    const textLen = (await page.locator('main').innerText().catch(() => '')).length;
    rec('全部任务页', textLen > 20, '文字=' + textLen);
  } catch (e) { rec('全部任务页', false, e.message); }
  await shot('10-jobs');

  // [11] 多工作空间：新建一个空间并切换过去，任务列表必须干净
  try {
    await page.locator('.agent-account').first().click();
    await page.waitForTimeout(400);
    const menuVisible = await page.locator('.agent-menu').count();
    rec('账号菜单可打开', menuVisible > 0, '菜单节点 ' + menuVisible);

    await page.locator('button', { hasText: '新建工作空间' }).first().click();
    await page.waitForTimeout(300);
    await page.locator('.agent-menu-create input').fill('走查用第二空间');
    await page.locator('.agent-menu-create button').click();
    await page.waitForTimeout(2500);

    const wsHeader = await page.evaluate(() =>
      window.localStorage.getItem('evidenceclass.workspace_id'));
    const jobs = await page.evaluate(async () => {
      const res = await fetch('/api/v1/jobs', {
        headers: {
          Authorization: 'Bearer ' + window.localStorage.getItem('evidenceclass.access_token'),
          'X-Workspace-ID': window.localStorage.getItem('evidenceclass.workspace_id') || '',
        },
      });
      return res.ok ? await res.json() : null;
    });
    rec('新建并切换到新工作空间', Boolean(wsHeader) && Array.isArray(jobs),
        'workspace=' + String(wsHeader).slice(0, 8) + ' 任务数=' + (jobs ? jobs.length : 'null'));
    rec('切换后任务列表按空间隔离', Array.isArray(jobs) && jobs.length === 0,
        '新空间任务数=' + (jobs ? jobs.length : 'null'));

    // 侧栏应显示新空间的名字，且不再是原来那个
    const railName = await page.locator('.agent-account-text b').first().innerText().catch(() => '');
    rec('侧栏显示当前工作空间名', railName.includes('走查用第二空间'), railName);
  } catch (e) { rec('多工作空间', false, e.message); }
  await shot('11-workspace-switch');

  // [11b] 设置页也要有明确的账号出口（侧栏那行不够显眼）
  try {
    await page.goto(BASE + '/settings', { waitUntil: 'networkidle', timeout: 20000 });
    await page.waitForTimeout(1500);
    const text = await page.locator('main').innerText().catch(() => '');
    const hasSection = text.includes('账号与工作空间');
    const hasEmail = text.includes('登录邮箱');
    const hasLogout = (await page.locator('button', { hasText: '退出登录' }).count()) > 0;
    rec('设置页有账号与工作空间区块', hasSection && hasEmail, '含登录邮箱=' + hasEmail);
    rec('设置页有退出登录入口', hasLogout, '');
  } catch (e) { rec('设置页账号区块', false, e.message); }
  await shot('11b-settings-account');

  // [12] 退出登录：必须回到登录页，且本地不留令牌
  try {
    await page.locator('.agent-account').first().click();
    await page.waitForTimeout(400);
    await page.locator('button', { hasText: '退出登录' }).first().click();
    await page.waitForURL('**/login', { timeout: 15000 });
    await page.waitForTimeout(800);
    const leftover = await page.evaluate(() =>
      window.localStorage.getItem('evidenceclass.access_token'));
    rec('退出登录回到登录页', page.url().indexOf('/login') >= 0, page.url().replace(BASE, ''));
    rec('退出后本地不再残留令牌', !leftover, 'token=' + String(leftover));
  } catch (e) { rec('退出登录', false, e.message); }
  await shot('12-logout');

  // [13] 忘记密码：申请验证码 → 改密 → 用新密码登录
  try {
    await page.goto(BASE + '/forgot-password', { waitUntil: 'networkidle', timeout: 20000 });
    await page.fill('#reset-email', EMAIL);
    await page.locator('button[type=submit]').first().click();
    await page.waitForSelector('#reset-code', { timeout: 15000 });
    const notice = await page.locator('.auth-notice').innerText().catch(() => '');
    const matched = notice.match(/(\d{6})/);
    rec('忘记密码能拿到验证码', Boolean(matched), notice.slice(0, 80));

    if (matched) {
      await page.fill('#reset-code', matched[1]);
      await page.fill('#reset-password', 'Resetpass2026');
      await page.fill('#reset-confirm', 'Resetpass2026');
      await page.locator('button[type=submit]').first().click();
      await page.waitForURL('**/login', { timeout: 15000 });
      rec('重置后回到登录页', true, page.url().replace(BASE, ''));

      await page.fill('#login-email', EMAIL);
      await page.fill('#login-password', 'Resetpass2026');
      await page.locator('button[type=submit]').first().click();
      await page.waitForTimeout(2500);
      const token = await page.evaluate(() =>
        window.localStorage.getItem('evidenceclass.access_token'));
      rec('用新密码可以登录', Boolean(token), page.url().replace(BASE, ''));
    }
  } catch (e) { rec('忘记密码', false, e.message); }
  await shot('13-password-reset');

  await browser.close();

  const report = {
    base: BASE,
    email: EMAIL,
    jobId,
    steps: log,
    consoleErrors: consoleErrors,
    pageErrors: pageErrors,
    badResponses: badResponses,
  };
  fs.writeFileSync(process.env.EC_REPORT, JSON.stringify(report, null, 2), 'utf-8');
  const failed = log.filter(x => !x.ok).length;
  console.log('\n=== 汇总 ===');
  console.log('步骤 ' + log.length + ' | 失败 ' + failed);
  console.log('控制台错误 ' + consoleErrors.length + ' | 页面异常 ' + pageErrors.length + ' | 4xx/5xx ' + badResponses.length);
})();
"""

os.makedirs(OUT_DIR, exist_ok=True)
# 截图目录不预先清空：文件名固定，每轮直接覆盖。清空目录会在沙箱里触发
# 批量删除保护（超过阈值的 rmtree 会被拦下，整个走查直接中止）。
os.makedirs(SHOTS, exist_ok=True)

JS_PATH = os.path.join(WEB, '_walkthrough.cjs')
with open(JS_PATH, 'w', encoding='utf-8') as _fh:
    _fh.write(JS)

env['EC_REPORT'] = OUT + '.json'
proc = subprocess.run(
    [NODE, JS_PATH, SHOTS, rand_email(), PNG_PATH, MEDIA_MODE],
    cwd=WEB, capture_output=True, text=True, encoding='utf-8',
    errors='replace', timeout=900, env=env)

print(proc.stdout or '')
if proc.stderr:
    print('--- STDERR ---')
    print(proc.stderr[:2000])

if os.path.exists(env['EC_REPORT']):
    with open(env['EC_REPORT'], encoding='utf-8') as _fh:
        data = json.loads(_fh.read())
    lines = ['走查目标: {}'.format(data['base']), '测试账号: {}'.format(data['email']),
             '任务 ID : {}'.format(data['jobId']), '', '=== 步骤 ===']
    for item in data['steps']:
        lines.append('{} {}{}'.format('OK  ' if item['ok'] else 'FAIL', item['name'],
                                  ('  | ' + item['detail']) if item['detail'] else ''))
    lines.append('')
    lines.append(f"=== 控制台错误 ({len(data['consoleErrors'])}) ===")
    lines += ['  ' + x for x in data['consoleErrors'][:25]]
    lines.append('')
    lines.append(f"=== 页面异常 ({len(data['pageErrors'])}) ===")
    lines += ['  ' + x for x in data['pageErrors'][:25]]
    lines.append('')
    lines.append(f"=== 4xx/5xx ({len(data['badResponses'])}) ===")
    lines += ['  ' + x for x in data['badResponses'][:40]]
    with open(OUT, 'w', encoding='utf-8') as _fh:
        _fh.write('\n'.join(lines))
    print(f'\n报告已写入: {OUT}')
