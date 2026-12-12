# Stop the background bfx-lender started by start.ps1.
# Offers already on the exchange stay there: pause the bot in the dashboard first to pull them back.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$pidFile = Join-Path $root 'data\lender.pid'
if (-not (Test-Path -LiteralPath $pidFile)) { 'bfx-lender is not running (no pid file).'; exit 0 }
$id = [int](Get-Content -LiteralPath $pidFile -TotalCount 1)
$proc = Get-CimInstance Win32_Process -Filter "ProcessId=$id"
if ($proc -and $proc.CommandLine -like '*bfxlender*') {
  Stop-Process -Id $id -Confirm:$false
  "bfx-lender stopped (pid $id)."
} else {
  "No bfx-lender process with pid $id; nothing was stopped."
}
Remove-Item -LiteralPath $pidFile -Confirm:$false
