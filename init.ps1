# Home Theater 首次安装：初始化空数据库
[CmdletBinding()]
param()
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $projectRoot "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }
& $python (Join-Path $projectRoot "backend\scripts\init_db.py") @args
$dbExit = $LASTEXITCODE

# 首次安装时可选启用本地语义检索；非交互环境跳过，用户之后仍可用
# setup-embedding.cmd 单独启用。数据库初始化失败时不要继续安装组件。
if ($dbExit -eq 0 -and -not [Console]::IsInputRedirected) {
    $answer = Read-Host "是否启用本地语义搜索（embedding）？需要额外依赖和模型文件，CPU/内存不足的 NAS 建议不启用 [y/N]"
    if ($answer -match '^(y|yes)$') {
        & $python (Join-Path $projectRoot "backend\scripts\setup_embedding.py") --enable
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[WARN] embedding 组件未启用成功；可稍后运行 setup-embedding.cmd 重试。" -ForegroundColor Yellow
        }
    }
}
exit $dbExit
