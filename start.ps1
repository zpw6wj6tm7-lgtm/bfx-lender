# Start bfx-lender in the background with no window.
#   .\start.ps1          dry-run: shows what it would do, sends nothing
#   .\start.ps1 -Live    places real funding offers
param([switch]$Live)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$data = Join-Path $root 'data'
New-Item -ItemType Directory -Force -Path $data | Out-Null

$pidFile = Join-Path $data 'lender.pid'
if (Test-Path -LiteralPath $pidFile) {
  $old = Get-CimInstance Win32_Process -Filter "ProcessId=$([int](Get-Content -LiteralPath $pidFile -TotalCount 1))"
  if ($old -and $old.CommandLine -like '*bfxlender*') { "bfx-lender is already running (pid $($old.ProcessId)). Run .\stop.ps1 first."; exit 1 }
}

# Resolve the real interpreter so the saved pid is the bot itself, not a launcher.
$launcher = Get-Command py -ErrorAction SilentlyContinue
if ($launcher) { $python = (& $launcher.Source -3 -c 'import sys; print(sys.executable)').Trim() } else { $python = (Get-Command python).Source }

$runArgs = @('-u', '-m', 'bfxlender', 'run')
if ($Live) { $runArgs += '--live' }
$proc = Start-Process -FilePath $python -ArgumentList $runArgs -WorkingDirectory $root -WindowStyle Hidden -PassThru `
  -RedirectStandardOutput (Join-Path $data 'lender.out.log') -RedirectStandardError (Join-Path $data 'lender.err.log')
Set-Content -LiteralPath $pidFile -Value $proc.Id -Encoding ascii
$mode = if ($Live) { 'LIVE' } else { 'dry-run' }
"bfx-lender started in $mode mode (pid $($proc.Id)). Log: data\lender.out.log"
