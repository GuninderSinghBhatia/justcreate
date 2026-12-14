@echo off
rem Starts the fine-tuned DESIGN.md model on this PC (http://127.0.0.1:8100/v1) and the JustCreate app.
rem The app's settings (%USERPROFILE%\JustCreate\settings.json) already point at this address, so
rem cluster and per-image DESIGN.md files go to the model while its window is open.
rem Close the "JustCreate model" window to stop the model; the app then falls back to Groq.
setlocal
set "PY=%USERPROFILE%\.unsloth\studio\unsloth_studio\Scripts\python.exe"
set "SERVER=%~dp0training\serve_local.py"
set "APP=%LOCALAPPDATA%\Programs\JustCreate\JustCreate.exe"
set "URL=http://127.0.0.1:8100/v1/models"

curl.exe -s -m 3 "%URL%" >nul 2>&1
if not errorlevel 1 (
  echo The model is already running.
  goto app
)

if not exist "%PY%" (
  echo Unsloth Studio's Python was not found at "%PY%".
  pause
  exit /b 1
)

echo Starting the model (about 30 seconds to load)...
start "JustCreate model" /min cmd /k "set HF_HOME=E:\hf-cache&& set HF_HUB_OFFLINE=1&& "%PY%" -u "%SERVER%""

set /a tries=0
:wait
ping -n 4 127.0.0.1 >nul
curl.exe -s -m 3 "%URL%" >nul 2>&1
if not errorlevel 1 goto up
set /a tries+=1
if %tries% lss 60 goto wait
echo The model did not start within 3 minutes. Check the "JustCreate model" window for errors.
pause
exit /b 1

:up
echo The model is running at http://127.0.0.1:8100/v1

:app
tasklist /fi "imagename eq JustCreate.exe" | find /i "JustCreate.exe" >nul
if errorlevel 1 (
  if exist "%APP%" (
    start "" "%APP%"
    echo JustCreate started; it uses the model.
  ) else (
    echo JustCreate is not installed at "%APP%".
  )
) else (
  echo JustCreate is running; its next DESIGN.md goes to the model.
)
ping -n 6 127.0.0.1 >nul
