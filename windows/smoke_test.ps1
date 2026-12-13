# Installs the setup file silently, starts the installed app with throwaway data,
# checks it and its Actual connector, then uninstalls it again.
param([Parameter(Mandatory)][string]$Setup)
$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:LOCALAPPDATA 'Programs\Family Finance'
$work = Join-Path $env:TEMP "ff-smoke-$PID"
if (Test-Path $dir) { throw "Family Finance is already installed in $dir; not touching it." }
function Check($what, $ok) { if (-not $ok) { throw "FAILED: $what" }; Write-Host "ok  $what" }

$p = Start-Process $Setup -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CURRENTUSER', '/TASKS=""' -PassThru
$p.WaitForExit()
Check "setup exit code $($p.ExitCode)" ($p.ExitCode -eq 0)
$app = $null
try {
  $start = Join-Path ([Environment]::GetFolderPath('Programs')) 'Family Finance.lnk'
  Check 'Start menu shortcut' (Test-Path $start)
  $python = Join-Path $dir 'python\python.exe'
  $machine = & $python -c "import platform, sysconfig; print(sysconfig.get_platform())"
  $want = if ((Get-CimInstance Win32_Processor | Select-Object -First 1).Architecture -eq 12) { 'win-arm64' } else { 'win-amd64' }
  Check "native Python ($machine)" ($machine -eq $want)

  New-Item -ItemType Directory -Force $work | Out-Null
  Set-Content (Join-Path $work 'settings.ini') "[app]`nname = Smoke test`nport = 8190`nactual_url = auto`nsync_hours = 4"
  $oldPath = $env:PATH
  $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"   # as on a PC without Python or Node
  $launch = Join-Path $dir 'app\windows\launch.py'
  $app = Start-Process $python -ArgumentList "`"$launch`" --installed --no-window --home `"$work`"" -PassThru -WindowStyle Hidden -RedirectStandardOutput "$work\out.txt" -RedirectStandardError "$work\err.txt"
  $up = $false
  foreach ($i in 1..60) { try { if ((Invoke-WebRequest http://127.0.0.1:8190/healthz -UseBasicParsing -TimeoutSec 3).Content -eq 'ok') { $up = $true; break } } catch { Start-Sleep 1 } }
  if (-not $up) { Get-Content "$work\out.txt", "$work\err.txt" }
  Check "app answers after about $i s" $up
  $page = (Invoke-WebRequest http://127.0.0.1:8190/setup -UseBasicParsing).Content
  Check 'first-run page, without a setup code' ($page -match 'Create account' -and $page -notmatch 'setup_code')
  Check 'stylesheet' ((Invoke-WebRequest http://127.0.0.1:8190/static/css/app.css -UseBasicParsing).StatusCode -eq 200)
  Check 'only this PC can reach it' (-not (Get-NetTCPConnection -State Listen -LocalPort 8190 | Where-Object LocalAddress -notin '127.0.0.1', '::1'))

  # The connector with the bundled Node: make a budget, split a purchase, read it back
  Copy-Item (Join-Path $PSScriptRoot '..\tests\connector_probe.mjs') (Join-Path $dir 'app\actual\probe.mjs')
  New-Item -ItemType Directory -Force (Join-Path $work 'budget') | Out-Null
  $ErrorActionPreference = 'Continue'
  $out = & (Join-Path $dir 'node\node.exe') (Join-Path $dir 'app\actual\probe.mjs') (Join-Path $work 'budget') 2>&1 | Out-String
  $ErrorActionPreference = 'Stop'
  if ($out -notmatch 'SPLIT true -1000,-500') { Write-Host $out }
  Check 'Actual connector reads and writes a budget' ($out -match 'SPLIT true -1000,-500')
  $env:PATH = $oldPath
} finally {
  if ($app -and -not $app.HasExited) { Stop-Process -Id $app.Id -Force; Start-Sleep 2 }
  $u = Start-Process (Join-Path $dir 'unins000.exe') -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART' -PassThru
  $u.WaitForExit(); Start-Sleep 5
  Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}
Check 'uninstalled cleanly' (-not (Test-Path $dir) -and -not (Test-Path $start))
Write-Host 'All checks passed.'
