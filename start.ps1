<#
  灵眸智课 · EvidenceClass Agent —— 一键启动

  用法（在项目根目录）：
      .\start.ps1          重启全部服务并打开浏览器（默认）
      .\start.ps1 -Keep    复用已在运行的服务，只补缺失的部分
      .\start.ps1 -Stop    只停止服务，不启动

  也可以直接双击 start.bat。

  为什么默认是"重启"：后端与 worker 只在启动时读取 .env 与代码。若只检测到
  端口被占用就跳过，改动配置后再点一次会看起来"没有任何变化"。所以默认先停掉
  本项目的旧进程，再拉起新的。

  脚本依次完成：
    1. 检查虚拟环境、.env、前端产物与模型配置
    2. 停止旧服务
    3. 启动 Docker 依赖（Postgres / Redis / MinIO）
    4. 启动后端 API —— 它同时托管前端页面，所以只需 8000 一个端口
    5. 启动 Celery worker —— 真正执行 Agent 的进程
    6. 等健康检查通过后打开浏览器
#>

param(
    [switch]$Stop,
    [switch]$Keep,
    # FunASR 语音服务：占用约 3.3GB 显存、首次加载约 3 分钟。
    # 只想跑画面证据时用 -WithoutFunasr 跳过它。
    [switch]$WithoutFunasr,
    [int]$FunasrPort = 9002
)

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
    # FunASR 服务跑在仓库内的 funasr/ 子目录，路径与主项目不同，
    # 必须单独匹配一次——否则旧实例不会被清理，会越积越多（每个约占 3.3GB 显存）。
    $funasrRoot = Join-Path (Split-Path -Parent $Root) 'funasr'
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            if (-not $_.CommandLine) { return $false }
            $isApiOrWorker = $_.CommandLine -like "*$Root*" -and
                ($_.CommandLine -like '*uvicorn*' -or $_.CommandLine -like '*celery*')
            $isFunasr = $_.CommandLine -like "*$funasrRoot*"
            return ($isApiOrWorker -or $isFunasr)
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

# ------------------------------------------------------------------ 只停止
if ($Stop) {
    Step '停止' '正在停止后端与 Agent worker…'
    Stop-ProjectServices
    Say ''
    Say '  已停止。重新运行本脚本即可再次启动。'
    exit 0
}

Say ''
Say '=============================================='
Say '  灵眸智课 · EvidenceClass Agent'
Say '=============================================='

# ------------------------------------------------------------------ 1 环境
Step '1/6' '检查运行环境'

if (-not (Test-Path $Python)) {
    Warn '找不到 .venv\Scripts\python.exe'
    Warn '请先准备虚拟环境：python -m venv .venv 然后 pip install -e .'
    exit 1
}
Ok 'Python 虚拟环境就绪'

$envFile = Join-Path $Root '.env'
$modelPath = ''
if (Test-Path $envFile) {
    Get-Content $envFile -Encoding UTF8 | ForEach-Object {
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
    Ok '已载入 .env'
} else {
    Warn '未找到 .env，将按默认的本地模式运行（SQLite + 内存存储）'
}

$modelReady = $false
if ($modelPath -and $modelPath -notlike '*replace-with*') {
    if (Test-Path $modelPath) {
        $modelReady = $true
        Ok "视觉模型：$modelPath（真实本地模型）"
    } else {
        Warn "LOCAL_QWEN_MODEL_PATH 指向的目录不存在：$modelPath"
        Warn '任务会退化到离线占位模型，观察内容将不是对图片的真实理解。'
    }
} else {
    Warn '未配置 LOCAL_QWEN_MODEL_PATH：将使用离线占位模型。'
    Warn '要得到对图片的真实分析，请在 .env 里把它设为本地模型目录。'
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

# ------------------------------------------------------------------ 2 重启
Step '2/6' '停止旧服务'
if ($Keep) {
    Ok '已按 -Keep 跳过停止步骤'
} else {
    Stop-ProjectServices
}

# ------------------------------------------------------------------ 3 依赖
Step '3/6' '启动依赖容器（Postgres / Redis / MinIO）'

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

# ------------------------------------------------------------------ 4 后端
Step '4/6' "启动后端 API（端口 $Port）"
if (Test-Port $Port) {
    Warn "端口 $Port 仍被其他程序占用，后端可能无法启动"
} else {
    Start-Process -FilePath $Python -WorkingDirectory $Root -ArgumentList @(
        '-m', 'uvicorn', 'apps.api.main:app', '--host', '127.0.0.1', '--port', "$Port"
    ) | Out-Null
    Ok '已在新窗口启动后端（关闭该窗口即停止后端）'
}

# ------------------------------------------------------------------ 5 worker
Step '5/6' '启动 Agent worker'
Start-Process -FilePath $Python -WorkingDirectory $Root -ArgumentList @(
    '-m', 'celery', '-A', 'apps.worker.celery_app:celery_app',
    'worker', '--loglevel=info', '--pool=solo', '--concurrency=1'
) | Out-Null
Ok '已在新窗口启动 worker（关闭该窗口即停止 worker）'

# ------------------------------------------------------------------ 5b 语音服务
if (-not $WithoutFunasr) {
    Step '5b' "启动 FunASR 语音服务（端口 $FunasrPort）"
    $funasrRoot = Join-Path (Split-Path -Parent $Root) 'funasr'
    $funasrPython = Join-Path $funasrRoot '.venv\Scripts\python.exe'
    $funasrModel = Join-Path $funasrRoot 'models\Fun-ASR-Nano-2512'

    if (-not (Test-Path -LiteralPath $funasrPython)) {
        Warn "未找到 FunASR 虚拟环境，跳过语音服务：$funasrPython"
    } elseif (-not (Test-Path -LiteralPath $funasrModel)) {
        Warn "未找到 FunASR 模型目录，跳过语音服务：$funasrModel"
    } elseif (Test-Port $FunasrPort) {
        Warn "端口 $FunasrPort 已被占用，跳过（可能已有语音服务在运行）"
    } else {
        # Start-Process 继承当前进程的环境变量，因此在这里设置模型目录。
        $env:FUNASR_MODEL_DIR = $funasrModel
        $env:FUNASR_HOST = '127.0.0.1'
        $env:FUNASR_PORT = "$FunasrPort"
        Start-Process -FilePath $funasrPython -WorkingDirectory $funasrRoot -ArgumentList @(
            '-m', 'uvicorn', 'app:app', '--host', '127.0.0.1', '--port', "$FunasrPort",
            '--workers', '1', '--app-dir', $funasrRoot
        ) | Out-Null
        Ok '已在新窗口启动 FunASR（首次加载模型约 3 分钟；就绪前任务不会有语音证据）'
    }
}

# ------------------------------------------------------------------ 6 就绪
Step '6/6' '等待服务就绪'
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
    Say '  使用流程 : 打开页面 → 「创建一个工作区」 → 注册 → 登录'
    Say '             → 新建分析 → 选「单图」→ 上传课堂图片 → 开始分析'
    if ($modelReady) {
        Say ''
        Warn '首次分析需要把视觉模型载入内存，可能等待 1-3 分钟；之后会快很多。'
    }
    Say ''
    Say '  停止服务 : .\start.ps1 -Stop'
} else {
    Write-Host '  后端未在预期时间内就绪。' -ForegroundColor Yellow
    Say "  请查看后端窗口里的报错，或手动访问 $Url/health/ready"
}
Say ''
