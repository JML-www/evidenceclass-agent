<#
  灵眸智课 · EvidenceClass Agent —— 一键启动

  用法（在项目根目录）：
      .\start.ps1          启动全部服务并打开浏览器
      .\start.ps1 -Stop    停止后端与 Agent worker

  也可以直接双击 start.bat。

  脚本依次完成：
    1. 检查虚拟环境与 .env
    2. 启动 Docker 依赖（Postgres / Redis / MinIO）
    3. 启动后端 API —— 它同时托管前端页面，所以只需 8000 一个端口
    4. 启动 Celery worker —— 真正执行 Agent 的进程
    5. 等健康检查通过后打开浏览器
#>

param([switch]$Stop)

$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root '.venv\Scripts\python.exe'
$Port = 8000
$Url = "http://127.0.0.1:$Port"

function Say { param($t) Write-Host $t }
function Step { param($n, $t) Write-Host ''; Write-Host "[$n] $t" -ForegroundColor Cyan }
function Ok { param($t) Write-Host "    $t" -ForegroundColor Green }
function Warn { param($t) Write-Host "    $t" -ForegroundColor Yellow }

function Test-Port {
  param($p)
  try {
    $client = New-Object System.Net.Sockets.TcpClient
    $client.Connect('127.0.0.1', $p)
    $client.Close()
    return $true
  } catch {
    return $false
  }
}

function Get-ProjectProcesses {
  Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object {
      $_.CommandLine -and $_.CommandLine -like "*$Root*" -and
      ($_.CommandLine -like '*uvicorn*' -or $_.CommandLine -like '*celery*')
    }
}

# ------------------------------------------------------------------ 停止
if ($Stop) {
  Step '停止' '正在停止后端与 Agent worker…'
  $procs = @(Get-ProjectProcesses)
  if ($procs.Count -eq 0) {
    Ok '没有找到正在运行的服务'
  }
  foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    Ok "已停止 PID $($p.ProcessId)"
  }
  exit 0
}

Say ''
Say '=============================================='
Say '  灵眸智课 · EvidenceClass Agent'
Say '=============================================='

# ------------------------------------------------------------------ 1 环境
Step '1/5' '检查运行环境'

if (-not (Test-Path $Python)) {
  Warn '找不到 .venv\Scripts\python.exe'
  Warn '请先准备虚拟环境：python -m venv .venv 然后 pip install -e .'
  exit 1
}
Ok 'Python 虚拟环境就绪'

$envFile = Join-Path $Root '.env'
if (Test-Path $envFile) {
  Get-Content $envFile -Encoding UTF8 | ForEach-Object {
    if ($_ -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$') {
      $name = $Matches[1]
      $value = $Matches[2]
      if ($value.StartsWith('"') -and $value.EndsWith('"') -and $value.Length -gt 1) {
        $value = $value.Substring(1, $value.Length - 2)
      }
      [Environment]::SetEnvironmentVariable($name, $value, 'Process')
    }
  }
  Ok '已载入 .env'
} else {
  Warn '未找到 .env，将按默认的本地模式运行（SQLite + 内存存储）'
}

$distIndex = Join-Path $Root 'apps\web\dist\index.html'
if (-not (Test-Path $distIndex)) {
  Warn '前端页面尚未构建，正在执行 npm run build（约 5 秒）…'
  Push-Location (Join-Path $Root 'apps\web')
  npm run build
  Pop-Location
}
if (Test-Path $distIndex) {
  Ok '前端页面产物就绪'
} else {
  Warn '前端构建失败：/ 只会返回 API 文档，页面无法显示'
}

# ------------------------------------------------------------------ 2 依赖
Step '2/5' '启动依赖容器（Postgres / Redis / MinIO）'

$dockerReady = $false
try {
  $null = & docker info --format '{{.ServerVersion}}' 2>$null
  if ($LASTEXITCODE -eq 0) { $dockerReady = $true }
} catch {
  $dockerReady = $false
}

if ($dockerReady) {
  $composeOut = & docker compose -f (Join-Path $Root 'deploy\docker-compose.yml') up -d postgres redis minio 2>&1
  if ($LASTEXITCODE -eq 0) {
    Ok '依赖容器已启动'
  } else {
    Warn '容器启动失败，docker 输出如下：'
    $composeOut | ForEach-Object { Warn "  $_" }
  }
} else {
  Warn 'Docker 未运行，已跳过容器启动。'
  Warn '没有 Postgres / Redis / MinIO 时：可以注册登录、可以浏览界面，'
  Warn '但上传图片会失败。请先打开 Docker Desktop，再重新运行本脚本。'
}

# ------------------------------------------------------------------ 3 后端
Step '3/5' "启动后端 API（端口 $Port）"
if (Test-Port $Port) {
  Ok "端口 $Port 已在监听，跳过启动"
} else {
  Start-Process -FilePath $Python -WorkingDirectory $Root -ArgumentList @(
    '-m', 'uvicorn', 'apps.api.main:app', '--host', '127.0.0.1', '--port', "$Port"
  ) | Out-Null
  Ok '已在新窗口启动后端（关闭该窗口即停止后端）'
}

# ------------------------------------------------------------------ 4 worker
Step '4/5' '启动 Agent worker'
$workers = @(Get-ProjectProcesses | Where-Object { $_.CommandLine -like '*celery*' })
if ($workers.Count -gt 0) {
  Ok "已有 worker 在运行（PID $($workers.ProcessId -join ', ')），跳过启动"
} else {
  Start-Process -FilePath $Python -WorkingDirectory $Root -ArgumentList @(
    '-m', 'celery', '-A', 'apps.worker.celery_app:celery_app',
    'worker', '--loglevel=info', '--pool=solo', '--concurrency=1'
  ) | Out-Null
  Ok '已在新窗口启动 worker（关闭该窗口即停止 worker）'
}

# ------------------------------------------------------------------ 5 就绪
Step '5/5' '等待服务就绪'
$ready = $false
for ($i = 0; $i -lt 40; $i++) {
  try {
    $resp = Invoke-WebRequest -Uri "$Url/health/ready" -UseBasicParsing -TimeoutSec 3
    if ($resp.StatusCode -eq 200) {
      $ready = $true
      break
    }
  } catch {
    Start-Sleep -Milliseconds 1200
  }
}

Say ''
if ($ready) {
  Write-Host '  服务已就绪，正在打开浏览器…' -ForegroundColor Green
  Start-Process $Url
  Say ''
  Say "  访问地址 : $Url"
  Say '  使用流程 : 打开页面 → 「创建一个工作区」 → 注册 → 用刚设置的密码登录'
  Say '             → 新建分析 → 选「单图」→ 上传课堂图片 → 开始分析'
  Say '  停止服务 : .\start.ps1 -Stop'
} else {
  Write-Host '  后端未在预期时间内就绪。' -ForegroundColor Yellow
  Say "  请查看后端窗口里的报错，或手动访问 $Url/health/ready"
}
Say ''
