# Home Theater 首次安装：初始化空数据库
[CmdletBinding()]
param()
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $projectRoot "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }
& $python (Join-Path $projectRoot "backend\scripts\init_db.py") @args
exit $LASTEXITCODE
