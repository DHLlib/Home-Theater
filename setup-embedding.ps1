# Home Theater 可选组件：本地语义搜索（embedding）
param(
    [switch]$Enable,
    [switch]$Disable,
    [switch]$Check,
    [switch]$SkipDepsInstall,
    [switch]$SkipModel
)

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $projectRoot "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }

$script = Join-Path $projectRoot "backend\scripts\setup_embedding.py"
$argsList = @($script)
if ($Enable) { $argsList += "--enable" }
if ($Disable) { $argsList += "--disable" }
if ($Check) { $argsList += "--check" }
if ($SkipDepsInstall) { $argsList += "--skip-deps-install" }
if ($SkipModel) { $argsList += "--skip-model" }
& $python @argsList
exit $LASTEXITCODE
