<#
  灵眸智课 · EvidenceClass Agent —— 本地零依赖启动

  特点：不需要 Docker、不需要 Postgres / Redis / MinIO。
        数据库用 SQLite 单文件，对象存储走进程内内存，Agent 直接在 API 进程里跑。
        模型全部用本机已有的：Qwen3.5-0.8B（视觉+问答）、FunASR（语音）、RapidOCR（文字）。

  用法（在项目根目录）：
      .\start-local.ps1                  启动全部（含 FunASR），并打开浏览器
      .\start-local.ps1 -WithoutFunasr   不启动语音服务（只跑画面链路，省显存）
      .\start-local.ps1 -Keep           复用已在运行的服务，只补缺失的部分
      .\start-local.ps1 -Stop           只停止服务

  与 start.ps1 的区别：start.ps1 走 Docker + Celery 那套，用于多租户与并发验证；
  本脚本走 SQLite + 进程内执行，用于本机做实验、跑演示。
#>

param(
    [switch]$Stop,
    [switch]$Keep,
    [switch]$WithoutFunasr,
    [switch]$NoBrowser,
    [int]$Port = 8000,
    [int]$FunasrPort = 9002
)

$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root '.venv\Scripts\python.exe'
$EnvFile = Join-Path $Root '.env.local'
$Url = "http://127.0.0.1:$Port"
$DistIndex = Join-Path $Root 'apps\web\dist\index.html'
$FunasrRoot = Join-Path (Split-Path -Parent $Root) 'funasr'
$FunasrPython = Join-Path $FunasrRoot '.venv\Scripts\python.exe'
$FunasrModel = Join-Path $FunasrRoot 'models\Fun-ASR-Nano-2512'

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
            if (-not $_.CommandLine) { return $false }
            $isApi = $_.CommandLine -like "*$Root*" -and $_.CommandLine -like '*uvicorn*'
            $isWorker = $_.CommandLine -like "*$Root*" -and $_.CommandLine -like '*celery*'
            $isFunasr = $_.CommandLine -like "*$FunasrRoot*"
            return ($isApi -or $isWorker -or $isFunasr)
        }
}

function Stop-ProjectServices {
    $procs = @(Get-ProjectProcesses)
    if ($procs.Count -eq 0) {
        Ok '没有正在运行的旧进程'
        return
    }
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        Ok "已停止 PID $($p.ProcessId)"
    }
    Start-Sleep -Seconds 2
}

# ---------------------------------------------------------------- 只停止
if ($Stop) {
    Step '停止' '正在停止本地服务…'
    Stop-ProjectServices
    Say ''
    Say '  已停止。重新运行 .\start-local.ps1 即可再次启动。'
    exit 0
}

Say ''
Say '=============================================='
Say '  灵眸智课 · EvidenceClass Agent（本地模式）'
Say '=============================================='

# ---------------------------------------------------------------- 1 环境
Step '1/5' '检查运行环境'

if (-not (Test-Path $Python)) {
    Warn '找不到 .venv\Scripts\python.exe'
    Warn '请先准备虚拟环境：python -m venv .venv 然后 pip install -e .'
    exit 1
}
Ok 'Python 虚拟环境就绪'

if (-not (Test-Path $EnvFile)) {
    Warn "未找到 .env.local：$EnvFile"
    Warn '本脚本依赖它切换到 SQLite + 进程内执行。请先恢复该文件。'
    exit 1
}

$modelPath = ''
Get-Content $EnvFile -Encoding UTF8 | ForEach-Object {
    if ($_ -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$') {
        $name = $Matches[1]
        $value = $Matches[2]
        if ($value.StartsWith('"') -and $value.EndsWith('"') -and $value.Length -gt 1) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        [Environment]::SetEnvironmentVariable($name, $value, 'Process')
        if ($name -eq 'LOCAL_QWEN_MODEL_PATH') { $modelPath = $value }
    }
}
Ok '已载入 .env.local（SQLite + 进程内执行）'

# 数据库与服务必须在同一个进程里共享内存对象存储，所以这里强制内联执行。
$env:EVIDENCECLASS_WORKER_MODE = 'inline'
$env:EVIDENCECLASS_OBJECT_STORE = 'memory'
$env:EVIDENCECLASS_CREATE_SCHEMA = '1'

# 模型状态：默认走智谱 GLM 云端免费档（文本 + 视觉两条独立链路），
# 本地 Qwen 只作为离线备用。这里只做「如实报告」，不再直接判定成败——
# 真正的可用性由界面里的「测试连通性」按钮和任务日志给出。
$glmKey = $env:GLM_API_KEY
$glmReady = [bool]($glmKey -and $glmKey.Trim())
if ($glmReady) {
    Ok "智谱 API Key 已配置（$(if ($env:GLM_BASE_URL) { $env:GLM_BASE_URL } else { 'https://open.bigmodel.cn/api/paas/v4' }）)"
} else {
    Warn '未配置 GLM_API_KEY —— 云端模型无法装配'
    Warn '请到 https://open.bigmodel.cn 新建 API Key，写入 .env.local 的 GLM_API_KEY='
    Warn '或启动后在「设置 → 模型能力」里改选离线模型（本地 Qwen / 确定性占位）'
}
$localReady = [bool]($modelPath -and (Test-Path $modelPath))
if ($localReady) {
    Ok "本地离线备用模型可用：$modelPath"
} else {
    Ok '本地 Qwen 未配置（离线备用选项不可用，不影响云端链路）'
}

$egress = $env:EVIDENCECLASS_EGRESS_POLICY
if (-not $egress) { $egress = 'local_only' }
if ($glmReady -and $egress -eq 'local_only') {
    Warn "出境策略为 local_only，云端调用会被拦下（改 .env.local 的 EVIDENCECLASS_EGRESS_POLICY）"
} else {
    Ok "数据出境策略：$egress"
}

if (-not (Test-Path $DistIndex)) {
    Warn '前端页面尚未构建，正在执行 npm run build…'
    Push-Location (Join-Path $Root 'apps\web')
    npm run build
    Pop-Location
}
if (Test-Path $DistIndex) { Ok '前端页面产物就绪' } else { Warn '前端构建失败：页面无法显示' }

# ---------------------------------------------------------------- 2 重启
Step '2/5' '停止旧服务'
if ($Keep) {
    Ok '已按 -Keep 跳过停止步骤'
} else {
    Stop-ProjectServices
}

# ---------------------------------------------------------------- 3 语音
$asrReady = $false
if ($WithoutFunasr) {
    Step '3/5' '跳过 FunASR 语音服务（按 -WithoutFunasr）'
    Warn '视频分析将只有画面证据，没有语音转写。'
    $env:FUNASR_BASE_URL = ''
} else {
    Step '3/5' "启动 FunASR 语音服务（端口 $FunasrPort）"
    if (-not (Test-Path -LiteralPath $FunasrPython)) {
        Warn "未找到 FunASR 虚拟环境，跳过：$FunasrPython"
        $env:FUNASR_BASE_URL = ''
    } elseif (-not (Test-Path -LiteralPath $FunasrModel)) {
        Warn "未找到 FunASR 模型目录，跳过：$FunasrModel"
        $env:FUNASR_BASE_URL = ''
    } elseif (Test-Port $FunasrPort) {
        Ok "端口 $FunasrPort 已有语音服务在运行，直接复用"
        $asrReady = $true
    } else {
        $env:FUNASR_MODEL_DIR = $FunasrModel
        $env:FUNASR_HOST = '127.0.0.1'
        $env:FUNASR_PORT = "$FunasrPort"
        Start-Process -FilePath $FunasrPython -WorkingDirectory $FunasrRoot -ArgumentList @(
            '-m', 'uvicorn', 'app:app', '--host', '127.0.0.1', '--port', "$FunasrPort",
            '--workers', '1', '--app-dir', $FunasrRoot
        ) | Out-Null
        $asrReady = $true
        Ok '已启动（首次加载模型约 1-3 分钟，就绪前任务不会带语音证据）'
    }
}

# ---------------------------------------------------------------- 4 后端
Step '4/5' "启动后端 API（端口 $Port，已托管前端页面）"
if (Test-Port $Port) {
    Warn "端口 $Port 已被占用，后端可能无法启动"
} else {
    Start-Process -FilePath $Python -WorkingDirectory $Root -ArgumentList @(
        '-m', 'uvicorn', 'apps.api.main:app', '--host', '127.0.0.1', '--port', "$Port",
        # 日志带时间戳与耗时：每秒一跳的轮询和用户的真实操作在默认格式下
        # 长得一样，加上耗时（正常应为个位数毫秒）才看得出请求是不是白跑的。
        '--log-level', 'info',
        '--access-log',
        '--no-use-colors'
    ) | Out-Null
    Ok '已在新窗口启动（关闭该窗口即停止后端）'
}

# ---------------------------------------------------------------- 5 就绪
Step '5/5' '等待服务就绪'
$ready = $false
for ($i = 0; $i -lt 40; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri "$Url/health/ready" -UseBasicParsing -TimeoutSec 3
        if ($resp.StatusCode -eq 200) { $ready = $true; break }
    } catch {
        Start-Sleep -Milliseconds 1200
    }
}

Say ''
if ($ready) {
    Write-Host '  服务已就绪' -ForegroundColor Green
    if (-not $NoBrowser) { Start-Process $Url }
    Say ''
    Say "  访问地址 : $Url"
    Say "  视觉模型 : $(if ($glmReady) { 'GLM 免费档 · glm-4v-flash（可在设置里切换）' } else { '云端不可用，请在设置里改选离线模型' })"
    Say "  文本模型 : $(if ($glmReady) { 'GLM 免费档 · glm-4-flash-250414（可在设置里切换）' } else { '云端不可用，请在设置里改选离线模型' })"
    Say "  语音转写 : $(if ($asrReady) { 'FunASR @ 127.0.0.1:' + $FunasrPort } else { '未启用' })"
    Say '  画面文字 : 本地 RapidOCR'
    Say ''
    Say '  使用流程 : 注册 → 登录 → 新建分析 → 上传课堂素材 → 看运行轨迹与证据'
    Say '  选模型   : 左侧「设置与模型能力」→ 模型能力 → 测试连接'
    if ($glmReady) {
        Say ''
        Warn '免费档并发较低：同时跑多个任务可能排队，遇到限流会自动退避重试。'
    }
    Say ''
    Say '  停止服务 : .\start-local.ps1 -Stop'
} else {
    Write-Host '  后端未在预期时间内就绪。' -ForegroundColor Yellow
    Say "  请查看后端窗口的报错，或手动访问 $Url/health/ready"
}
Say ''
