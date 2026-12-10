<#
.SYNOPSIS
    DMIT Special PID Monitor & Sniper — Windows 10/11 一键环境自检、前端打包与启动脚本
.DESCRIPTION
    兼容 Windows PowerShell 5.1 与 PowerShell 7+：
    1. 检查 uv、Node.js/npm 及本机 Chrome/Edge 浏览器；
    2. 首次运行时基于 .env.example 自动生成包含 20 位高强度随机管理员密码的 .env；
    3. 自动检测或按 -RebuildFrontend 参数构建前端静态包 (frontend/dist/index.html)；
    4. 执行 uv sync 同步依赖并拉起单端口 FastAPI 服务。
#>
[CmdletBinding()]
param(
    [string]$AppHost = "",
    [int]$AppPort = 0,
    [switch]$RebuildFrontend,
    [switch]$CheckOnly
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$RepoRoot = Split-Path -Parent $ScriptDir
Set-Location $RepoRoot

function New-SecurePassword {
    param([int]$Length = 20)
    $Chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    $Bytes = New-Object byte[] $Length
    $Rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $Rng.GetBytes($Bytes)
    } finally {
        $Rng.Dispose()
    }
    $Builder = New-Object System.Text.StringBuilder
    for ($i = 0; $i -lt $Length; $i++) {
        $Idx = $Bytes[$i] % $Chars.Length
        [void]$Builder.Append($Chars[$Idx])
    }
    return $Builder.ToString()
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  DMIT Special PID Monitor & Sniper (v1.0) - Windows Launcher" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# 1. Check uv
$UvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $UvCmd) {
    throw "未检测到 'uv'。请先执行 'pip install uv' 或 'winget install astral-sh.uv' 安装后重试。"
}
Write-Host "[OK] Python uv 工具链: $($UvCmd.Source)" -ForegroundColor Green

# 2. Check Chrome / Edge executable
$BrowserCandidates = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
)
$FoundBrowser = $null
foreach ($Cand in $BrowserCandidates) {
    if ($Cand -and (Test-Path -LiteralPath $Cand)) {
        $FoundBrowser = $Cand
        break
    }
}
if ($FoundBrowser) {
    Write-Host "[OK] 检测到本机 Chromium 内核浏览器: $FoundBrowser" -ForegroundColor Green
} else {
    Write-Warning "未在标准路径检测到 Chrome 或 Edge，请在 .env 中手动指定 BROWSER_EXECUTABLE_PATH。"
}

# 3. Bootstrap .env with random 20-char ADMIN_PASSWORD on first run
$EnvPath = Join-Path $RepoRoot ".env"
$EnvExamplePath = Join-Path $RepoRoot ".env.example"
if (-not (Test-Path -LiteralPath $EnvPath)) {
    if (-not (Test-Path -LiteralPath $EnvExamplePath)) {
        throw "缺少 .env.example 模板文件，无法初始化 .env。"
    }
    $GeneratedPass = New-SecurePassword -Length 20
    $TemplateText = [System.IO.File]::ReadAllText($EnvExamplePath, [System.Text.Encoding]::UTF8)
    $UpdatedText = [System.Text.RegularExpressions.Regex]::Replace(
        $TemplateText,
        "(?m)^ADMIN_PASSWORD=.*$",
        "ADMIN_PASSWORD=$GeneratedPass"
    )
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($EnvPath, $UpdatedText, $Utf8NoBom)

    Write-Host ""
    Write-Host "------------------------------------------------------------" -ForegroundColor Yellow
    Write-Host "  首次启动：已自动创建 .env 配置文件！" -ForegroundColor Yellow
    Write-Host "  管理员账号 (ADMIN_USERNAME) : admin" -ForegroundColor Yellow
    Write-Host "  初始密码   (ADMIN_PASSWORD) : $GeneratedPass" -ForegroundColor Yellow
    Write-Host "  真实下单   (ENABLE_LIVE_ORDERS): false (安全演练保护中)" -ForegroundColor Yellow
    Write-Host "------------------------------------------------------------" -ForegroundColor Yellow
    Write-Host ""
} else {
    Write-Host "[OK] 已加载现有配置文件: $EnvPath" -ForegroundColor Green
}

# Read host/port defaults from .env if not overridden via CLI flags
$EnvLines = Get-Content -LiteralPath $EnvPath -Encoding UTF8
$EnvHost = "127.0.0.1"
$EnvPort = 8090
foreach ($Line in $EnvLines) {
    if ($Line -match "^\s*APP_HOST\s*=\s*(.+)\s*$") {
        $Val = $Matches[1].Trim()
        if ($Val) { $EnvHost = $Val }
    }
    if ($Line -match "^\s*APP_PORT\s*=\s*(\d+)\s*$") {
        $EnvPort = [int]$Matches[1]
    }
}
$ResolvedHost = if ($AppHost) { $AppHost } else { $EnvHost }
$ResolvedPort = if ($AppPort -gt 0) { $AppPort } else { $EnvPort }

# 4. Build frontend if dist/index.html is missing or -RebuildFrontend passed
$FrontendDir = Join-Path $RepoRoot "frontend"
$DistIndex = Join-Path $FrontendDir "dist\index.html"
if ($RebuildFrontend -or (-not (Test-Path -LiteralPath $DistIndex))) {
    $NpmCmd = Get-Command npm -ErrorAction SilentlyContinue
    if (-not $NpmCmd) {
        throw "前端产物 frontend\dist\index.html 尚未构建，且未检测到 Node.js / npm。请安装 Node.js 20+ 后重试。"
    }
    Write-Host "[BUILD] 正在构建前端控制台静态包 (frontend/dist)..." -ForegroundColor Cyan
    Push-Location $FrontendDir
    try {
        if (-not (Test-Path -LiteralPath (Join-Path $FrontendDir "node_modules"))) {
            & npm install --no-audit --no-fund
            if ($LASTEXITCODE -ne 0) { throw "npm install 执行失败 (exit=$LASTEXITCODE)" }
        }
        & npm run build
        if ($LASTEXITCODE -ne 0) { throw "npm run build 执行失败 (exit=$LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
}
Write-Host "[OK] 前端静态资源就绪: $DistIndex" -ForegroundColor Green

# 5. Sync Python dependencies via uv
Write-Host "[SYNC] 正在校验并同步 Python 运行环境 (uv sync)..." -ForegroundColor Cyan
& uv sync --locked
if ($LASTEXITCODE -ne 0) {
    throw "uv sync 执行失败 (exit=$LASTEXITCODE)"
}

if ($CheckOnly) {
    & uv run --no-sync python -c "from backend.main import app"
    if ($LASTEXITCODE -ne 0) {
        throw "FastAPI 入口 backend.main:app 加载失败 (exit=$LASTEXITCODE)"
    }
    Write-Host "[READY] 环境自检全部通过 (-CheckOnly)，可随时启动服务 http://${ResolvedHost}:${ResolvedPort}" -ForegroundColor Green
    exit 0
}

Write-Host ""
Write-Host "[START] 正在启动 DMIT Sniper 控制台 -> http://${ResolvedHost}:${ResolvedPort}" -ForegroundColor Green
Write-Host "        按 Ctrl+C 可优雅关闭服务与浏览器子进程树。" -ForegroundColor Gray
& uv run --no-sync uvicorn backend.main:app --host $ResolvedHost --port $ResolvedPort
exit $LASTEXITCODE
