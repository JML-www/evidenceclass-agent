$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) { $Python = "python" }

Write-Host "[stage13] ruff"
& $Python -m ruff check packages apps tests evals
if ($LASTEXITCODE -ne 0) { throw "ruff failed" }

Write-Host "[stage13] pytest (unit + integration)"
& $Python -m pytest -q tests/unit tests/integration
if ($LASTEXITCODE -ne 0) { throw "pytest failed" }

Write-Host "[stage13] tenant isolation and RBAC matrix"
& $Python -m pytest -q tests/unit/api/test_stage13_rbac.py
if ($LASTEXITCODE -ne 0) { throw "RBAC matrix failed" }

Write-Host "[stage13] file-safety matrix (traversal, spoofed file, oversize, HTML injection, cross-tenant download)"
& $Python -m pytest -q tests/unit/security/test_stage13_file_safety.py
if ($LASTEXITCODE -ne 0) { throw "file-safety matrix failed" }

Write-Host "[stage13] model egress switch (policy parsing, adapter guard, workspace policy actually applied)"
& $Python -m pytest -q tests/unit/security/test_stage13_egress.py tests/unit/security/test_stage13_egress_workspace.py
if ($LASTEXITCODE -ne 0) { throw "egress gate failed" }

Write-Host "[stage13] privacy lifecycle (soft delete, retention, purge, audit survives)"
& $Python -m pytest -q tests/unit/security/test_stage13_retention.py
if ($LASTEXITCODE -ne 0) { throw "retention gate failed" }

Write-Host "[stage13] threat-model coverage"
$ThreatModel = Join-Path $ProjectRoot "docs\threat-model.md"
if (-not (Test-Path -LiteralPath $ThreatModel)) { throw "docs/threat-model.md is missing" }
$Required = @(
    '跨租户', '恶意媒体', 'Prompt Injection', 'Tool 参数注入', '模型数据外发',
    '预签名 URL', '日志泄漏', 'HTML 注入', '供应链', '未成年人数据'
)
$Text = Get-Content -LiteralPath $ThreatModel -Raw -Encoding UTF8
$Missing = @($Required | Where-Object { $Text -notlike "*$_*" })
if ($Missing.Count -gt 0) {
    throw "threat model is missing required risk areas: $($Missing -join ', ')"
}
Write-Host "[stage13]   all 10 required risk areas covered"

Write-Host "[stage13] video perception path (frames must be images, never data:video/*)"
& $Python -m pytest -q tests/unit/worker/test_video_frame_sampling.py
if ($LASTEXITCODE -ne 0) { throw "video frame-sampling gate failed" }

Write-Host "Stage 13 acceptance passed: RBAC matrix, file safety, model egress switch, privacy lifecycle, threat model and the video perception path are all green."
