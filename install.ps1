# Home Theater 首次部署：安装依赖、初始化数据库，可选启用本地语义搜索。
[CmdletBinding()]
param(
    [switch]$WithEmbedding,
    [switch]$NoEmbedding,
    [switch]$NonInteractive
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$backendDir = Join-Path $projectRoot "backend"
$frontendDir = Join-Path $projectRoot "frontend"
$venvPython = Join-Path $backendDir ".venv\Scripts\python.exe"
$envFile = Join-Path $backendDir ".env"

function Fail($message) {
    Write-Host "[ERROR] $message" -ForegroundColor Red
    exit 1
}

function Get-EnvValue($key, $defaultValue) {
    if (-not (Test-Path $envFile)) { return $defaultValue }
    $escaped = [regex]::Escape($key)
    foreach ($line in Get-Content $envFile -Encoding UTF8) {
        if ($line -match "^\s*$escaped\s*=\s*(.*?)\s*$") {
            return $matches[1]
        }
    }
    return $defaultValue
}

if ($WithEmbedding -and $NoEmbedding) {
    Fail "-WithEmbedding 与 -NoEmbedding 不能同时使用"
}

$pythonExe = $null
if (Test-Path $venvPython) {
    $pythonExe = $venvPython
} else {
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCmd) {
        Fail "未找到 Python。请先安装 Python 3.11+，并勾选加入 PATH。"
    }
    $pythonExe = "python"
}

$npmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $npmCmd) { $npmCmd = Get-Command npm -ErrorAction SilentlyContinue }
if (-not $npmCmd) {
    Fail "未找到 Node.js / npm。请先安装 Node.js 18+。"
}
$npmExe = $npmCmd.Source

# 配置模板只在缺失时创建，不覆盖用户已有配置。
if (-not (Test-Path $envFile)) {
    $example = Join-Path $backendDir ".env.example"
    if (-not (Test-Path $example)) { Fail "缺少 backend/.env.example" }
    Copy-Item $example $envFile
    Write-Host "[INFO] 已创建 backend/.env（请检查数据库连接配置）" -ForegroundColor Cyan
}

$dbUrl = $env:DATABASE_URL
if (-not $dbUrl) { $dbUrl = Get-EnvValue "DATABASE_URL" "" }
if (-not $dbUrl -or $dbUrl -match "user:password|your_password") {
    Write-Host "[WARN] 请先编辑 backend/.env 设置 DATABASE_URL，然后重新运行 install.cmd。" -ForegroundColor Yellow
    exit 1
}

if (-not (Test-Path $venvPython)) {
    Write-Host "[INFO] 创建 backend/.venv ..."
    & $pythonExe -m venv (Join-Path $backendDir ".venv")
    if ($LASTEXITCODE -ne 0) { Fail "创建 Python 虚拟环境失败" }
}
$pythonExe = $venvPython
if (-not (Test-Path $pythonExe)) { Fail "虚拟环境中的 Python 不存在：$pythonExe" }

Write-Host "[INFO] 安装后端依赖（默认不包含 embedding）..." -ForegroundColor Cyan
Push-Location $backendDir
try {
    & $pythonExe -m pip install -e .
    if ($LASTEXITCODE -ne 0) { Fail "后端依赖安装失败" }
} finally {
    Pop-Location
}

Write-Host "[INFO] 安装前端依赖..." -ForegroundColor Cyan
Push-Location $frontendDir
try {
    & $npmExe install
    if ($LASTEXITCODE -ne 0) { Fail "前端依赖安装失败" }
} finally {
    Pop-Location
}

# 已有数据库只做结构校验；空库才执行首次初始化。
$schemaCheck = & $pythonExe (Join-Path $backendDir "scripts\update_db.py") --check 2>&1
if ($LASTEXITCODE -eq 0) {
    Write-Host "[OK] 数据库已初始化且结构版本匹配" -ForegroundColor Green
} else {
    Write-Host "[INFO] 初始化空数据库..." -ForegroundColor Cyan
    & $pythonExe (Join-Path $backendDir "scripts\init_db.py")
    if ($LASTEXITCODE -ne 0) {
        Write-Host $schemaCheck
        Fail "数据库初始化失败；如果已有应用表，请改用 update.cmd"
    }
}

$shouldEnableEmbedding = $false
$embeddingEnabled = Get-EnvValue "EMBEDDING_ENABLED" "false"
if ($WithEmbedding) {
    $shouldEnableEmbedding = $true
} elseif ($NoEmbedding -or $NonInteractive) {
    $shouldEnableEmbedding = $false
} elseif ($embeddingEnabled -match "^(true|1|yes|on)$") {
    Write-Host "[INFO] 本地语义搜索已在配置中启用，跳过选择" -ForegroundColor Cyan
} elseif (-not [Console]::IsInputRedirected) {
    $answer = Read-Host "是否启用本地语义搜索（embedding）？默认关闭；需要额外依赖和模型，首次建索引可能较久 [y/N]"
    if ($answer -match "^(y|yes)$") {
        $shouldEnableEmbedding = $true
    }
}

if ($shouldEnableEmbedding) {
    & $pythonExe (Join-Path $backendDir "scripts\setup_embedding.py") --enable
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[WARN] embedding 组件未启用成功；可稍后运行 setup-embedding.cmd 重试。" -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "部署准备完成。生产启动：.\start.cmd；开发模式：.\start.cmd -Dev" -ForegroundColor Green
if ($shouldEnableEmbedding) {
    Write-Host "语义索引会在后台建立，进度：http://localhost:8000/api/embedding/status" -ForegroundColor Cyan
}
exit 0
