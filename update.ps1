# Home Theater 数据库更新（升级程序后运行）
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $projectRoot "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }
& $python (Join-Path $projectRoot "backend\scripts\update_db.py") @args
exit $LASTEXITCODE
