# Run at Windows logon (by the shortcut in the Startup folder): starts bfx-lender in the background with REAL lending.
# Right after logon the network or the VPN may not be ready, and the bot checks its API key before it starts,
# so a first attempt can stop at once. This waits, looks whether the bot stayed up, and tries again.
# What happened is written to data\autostart.log.
param([int]$Tries = 20, [int]$SettleSeconds = 20, [int]$PauseSeconds = 40)
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$data = Join-Path $root 'data'
New-Item -ItemType Directory -Force -Path $data | Out-Null
$log = Join-Path $data 'autostart.log'
$pidFile = Join-Path $data 'lender.pid'

function Note([string]$text) {
  Add-Content -LiteralPath $log -Value ('{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $text) -Encoding ascii
}

function Running {
  if (-not (Test-Path -LiteralPath $pidFile)) { return $null }
  $id = [int](Get-Content -LiteralPath $pidFile -TotalCount 1)
  $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$id"
  if ($proc -and $proc.CommandLine -like '*bfxlender*') { return $id }
  return $null
}

$already = Running
if ($already) { Note "already running (pid $already): nothing to do"; exit 0 }

for ($try = 1; $try -le $Tries; $try++) {
  # Called in this process, not through a second powershell whose output is read from a pipe: the bot
  # would inherit that pipe and keep it open for as long as it runs, and this script would never end.
  try { $out = (& (Join-Path $root 'start.ps1') -Live | Out-String).Trim() } catch { $out = "start.ps1 failed: $_" }
  Note "try ${try}: $out"
  Start-Sleep -Seconds $SettleSeconds
  $id = Running
  if ($id) { Note "running (pid $id)"; exit 0 }
  Note 'it stopped right away (the reason is in data\lender.out.log and data\lender.err.log); waiting before the next try'
  Start-Sleep -Seconds $PauseSeconds
}
Note "gave up after $Tries tries"
exit 1
