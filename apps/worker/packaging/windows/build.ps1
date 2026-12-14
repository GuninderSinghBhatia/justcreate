# Builds the Windows installer: PyInstaller bundle → (signed exes) → Inno Setup → (signed installer).
#   powershell -File packaging/windows/build.ps1            (from apps/worker)
#
# Environment:
#   CHROME_EXTENSION_ID       Chrome Web Store id (required for a release; allowed_origins + external install)
#   EDGE_EXTENSION_ID         Edge Add-ons id, if the extension is published there too (optional)
#   WINDOWS_CERT_PFX_BASE64   code-signing certificate (.pfx, base64) and its password; without them the
#   WINDOWS_CERT_PASSWORD     build is unsigned (fine locally, refused by the auto-updater)
#   ISCC                      path to ISCC.exe if it isn't in the default Inno Setup 6 folder
# Output: build/installer/JustCreate-Setup-<version>.exe and its .sha256
$ErrorActionPreference = 'Stop'
$root = Resolve-Path (Join-Path $PSScriptRoot '..\..')
Set-Location $root

$version = (uv run python -c "from worker.version import APP_VERSION; print(APP_VERSION)").Trim()
Write-Host "JustCreate $version"
if (-not $env:CHROME_EXTENSION_ID) { Write-Warning 'CHROME_EXTENSION_ID is not set: the installed host will refuse every extension' }

# The canvas board page (apps/desktop-board → worker/ui_board_app), bundled by the spec.
Push-Location (Join-Path $root '..\..')
try {
  npm run build -w desktop-board
  if ($LASTEXITCODE) { throw 'building the board page failed' }
} finally { Pop-Location }

uv run --with 'pyinstaller>=6.10,<7' pyinstaller packaging/justcreate.spec --noconfirm --distpath build/dist --workpath build/work
if ($LASTEXITCODE) { throw 'PyInstaller failed' }
$bundle = Join-Path $root 'build\dist\JustCreate'

$isccArgs = @("/DAppVersion=$version", "/DSourceDir=$bundle", "/DOutputDir=$(Join-Path $root 'build\installer')",
              "/DExtensionId=$($env:CHROME_EXTENSION_ID -replace ',.*$', '')")
$pfx = $null
if ($env:WINDOWS_CERT_PFX_BASE64) {
  $signtool = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe" | Sort-Object FullName | Select-Object -Last 1
  if (-not $signtool) { throw 'signtool.exe not found (Windows SDK)' }
  $pfx = Join-Path $env:RUNNER_TEMP 'justcreate.pfx'
  if (-not $env:RUNNER_TEMP) { $pfx = Join-Path $env:TEMP 'justcreate.pfx' }
  [IO.File]::WriteAllBytes($pfx, [Convert]::FromBase64String($env:WINDOWS_CERT_PFX_BASE64))
  $sign = "`"$($signtool.FullName)`" sign /fd sha256 /tr http://timestamp.digicert.com /td sha256 /f `"$pfx`" /p `"$env:WINDOWS_CERT_PASSWORD`""
  foreach ($exe in 'JustCreate.exe', 'justcreate-host.exe') {
    cmd /c "$sign `"$(Join-Path $bundle $exe)`""
    if ($LASTEXITCODE) { throw "signing $exe failed" }
  }
  $isccArgs += '/DSign', "/Sjc=$sign `$f"
} else {
  Write-Warning 'No WINDOWS_CERT_PFX_BASE64: building an unsigned installer'
}

$iscc = if ($env:ISCC) { $env:ISCC } else { "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" }
try {
  & $iscc @isccArgs packaging/windows/JustCreate.iss
  if ($LASTEXITCODE) { throw 'Inno Setup failed' }
} finally {
  if ($pfx) { Remove-Item $pfx -Force -ErrorAction SilentlyContinue }
}

$installer = Join-Path $root "build\installer\JustCreate-Setup-$version.exe"
$hash = (Get-FileHash $installer -Algorithm SHA256).Hash.ToLower()
Set-Content -Path "$installer.sha256" -Value $hash -Encoding ascii -NoNewline
Write-Host "built $installer ($hash)"
