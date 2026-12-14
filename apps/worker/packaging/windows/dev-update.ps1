# Keeps this PC's installed JustCreate on the latest commit of origin/main (a local "dev channel").
#
#   powershell -File packaging/windows/dev-update.ps1 -Install     clone, register the task, build + install now
#   powershell -File packaging/windows/dev-update.ps1              one check (what the task runs)
#   powershell -File packaging/windows/dev-update.ps1 -Force       rebuild + reinstall even if main hasn't moved
#   powershell -File packaging/windows/dev-update.ps1 -Uninstall   remove the task (the clone and app stay)
#
# Every -IntervalMinutes a scheduled task fetches origin/main into its own clone
# (%LOCALAPPDATA%\JustCreate-dev\src, never your working folder). On a new commit it builds the installer
# with build.ps1 and runs it silently: the installer closes the app, replaces it and starts it again
# (queued captures wait in the app's SQLite queue). Nothing is published, and builds are unsigned, which
# is fine here because they are installed directly, not through the auto-updater.
# The task runs the clone's copy of this script, so changes to it arrive with main as well.
# Log: %LOCALAPPDATA%\JustCreate-dev\update.log
param([switch]$Install, [switch]$Uninstall, [switch]$Force, [int]$IntervalMinutes = 15)
$ErrorActionPreference = 'Stop'
$code = 0
$head = ''

$TaskName = 'JustCreate dev update'
$Home_ = Join-Path $env:LOCALAPPDATA 'JustCreate-dev'
$Src = Join-Path $Home_ 'src'
$State = Join-Path $Home_ 'last-built.txt'
$Failed = Join-Path $Home_ 'last-failed.txt'
$Log = Join-Path $Home_ 'update.log'
$AppDir = Join-Path $env:LOCALAPPDATA 'Programs\JustCreate'
New-Item -ItemType Directory -Force $Home_ | Out-Null

function Write-Log([string]$msg) {
  $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg"
  Add-Content -Path $Log -Value $line -Encoding utf8
  Write-Host $line
}

function Invoke-Native([string]$what, [scriptblock]$run) {
  # Native tools write progress to stderr; only the exit code decides.
  $ErrorActionPreference = 'Continue'
  & $run 2>&1 | ForEach-Object { Add-Content -Path $Log -Value "    $_" -Encoding utf8 }
  if ($LASTEXITCODE) { throw "$what failed (exit $LASTEXITCODE)" }
}

if ($Uninstall) {
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
  Write-Log "task '$TaskName' removed"
  return
}

if ($Install) {
  if (-not (Test-Path (Join-Path $Src '.git'))) {
    $origin = (git -C $PSScriptRoot remote get-url origin).Trim()
    Write-Log "cloning $origin -> $Src"
    Invoke-Native 'git clone' { git clone --branch main $origin $Src }
  }
  $script = Join-Path $Src 'apps\worker\packaging\windows\dev-update.ps1'
  $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
  $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
  $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
  $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Force | Out-Null
  Write-Log "task '$TaskName' registered: every $IntervalMinutes min, runs $script"
  $Force = $true  # bring the app up to date now
}

# One run at a time (the task and a manual run could overlap).
$mutex = New-Object System.Threading.Mutex($false, 'Local\JustCreateDevUpdate')
if (-not $mutex.WaitOne(0)) { Write-Host 'another update is running'; return }
try {
  Push-Location $Src
  try {
    Invoke-Native 'git fetch' { git fetch --quiet origin main }
    $head = (git rev-parse origin/main).Trim()
    $last = if (Test-Path $State) { (Get-Content $State -Raw).Trim() } else { '' }
    if ($head -eq $last -and -not $Force) { return }  # nothing new: stay quiet, no log line every 15 min
    $failed = if (Test-Path $Failed) { (Get-Content $Failed -Raw).Trim() } else { '' }
    if ($head -eq $failed -and -not $Force) { return }  # this commit already failed: wait for the next one

    $subject = (git log -1 --format=%s $head).Trim()
    Write-Log "building $($head.Substring(0, 7)) ($subject)"
    Invoke-Native 'git reset' { git reset --hard --quiet $head }
    Invoke-Native 'git clean' { git clean -fd --quiet }  # keeps ignored node_modules / .venv / build for speed

    # The installed native-host manifest names the extension this machine uses; keep it.
    $manifest = Join-Path $AppDir 'com.justcreate.app.json'
    if (-not $env:CHROME_EXTENSION_ID -and (Test-Path $manifest)) {
      $origins = (Get-Content $manifest -Raw | ConvertFrom-Json).allowed_origins
      $env:CHROME_EXTENSION_ID = (($origins | ForEach-Object { $_ -replace '^chrome-extension://|/$', '' }) -join ',')
    }
    if (-not $env:ISCC) {
      $env:ISCC = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
                    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
      if (-not $env:ISCC) { throw 'Inno Setup 6 (ISCC.exe) not found' }
    }

    Invoke-Native 'npm install' { npm install --no-audit --no-fund --loglevel=error }
    Push-Location (Join-Path $Src 'apps\worker')
    try {
      Invoke-Native 'build.ps1' { powershell -NoProfile -ExecutionPolicy Bypass -File packaging\windows\build.ps1 }
      $installer = Get-ChildItem 'build\installer\JustCreate-Setup-*.exe' | Sort-Object LastWriteTime | Select-Object -Last 1
    } finally { Pop-Location }

    Write-Log "installing $($installer.Name)"
    # Not -Wait: in PowerShell 5.1 it waits for the whole process tree, and the installer starts the app.
    $p = Start-Process -FilePath $installer.FullName -PassThru `
      -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CLOSEAPPLICATIONS'
    $p.WaitForExit()
    if ($p.ExitCode) { throw "installer failed (exit $($p.ExitCode))" }
    Set-Content -Path $State -Value $head -Encoding ascii -NoNewline
    Remove-Item $Failed -ErrorAction SilentlyContinue
    Write-Log "installed $($head.Substring(0, 7))"
  } finally { Pop-Location }
} catch {
  Write-Log "FAILED: $_ (retried on the next commit to main, or with -Force)"
  if ($head) { Set-Content -Path $Failed -Value $head -Encoding ascii -NoNewline }
  $code = 1
} finally {
  $mutex.ReleaseMutex()
}
if ($code) { exit $code }
