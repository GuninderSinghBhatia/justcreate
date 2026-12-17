$env:PATH="$HOME\.unsloth\studio\unsloth_studio\Lib\site-packages\torch\lib;$env:PATH"
$ErrorActionPreference='Stop'
$bin=Join-Path $HOME '.unsloth\llama.cpp\build\bin\Release\llama-server.exe'
$model='data\eval\model\verified.gguf'
if ((Get-FileHash -LiteralPath $model -Algorithm SHA256).Hash -ne '00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4') {throw 'Model checksum mismatch'}
$server=Start-Process -FilePath $bin -ArgumentList '-m data\eval\model\verified.gguf --alias qwen35-q4 --host 127.0.0.1 --port 18084 -ngl 99 -np 4 -c 40960 --reasoning off' -WindowStyle Hidden -PassThru -WorkingDirectory (Get-Location).Path -RedirectStandardOutput data\eval\server.out -RedirectStandardError data\eval\server.err
try {
    for ($i=0;$i -lt 90;$i++) {
        if ($server.HasExited) {Get-Content data\eval\server.err -Tail 10; throw 'Server stopped'}
        try {$health=Invoke-RestMethod -Uri 'http://127.0.0.1:18084/health' -TimeoutSec 2; if ($health.status -eq 'ok') {break}} catch {}
        Start-Sleep -Seconds 1
    }
    if ($health.status -ne 'ok') {throw 'Server not ready'}
    .\.venv\Scripts\python.exe -u -m src.eval_generate @args
    if ($LASTEXITCODE -ne 0) {throw 'Generation failed'}
} finally {
    if (!$server.HasExited) {Stop-Process -Id $server.Id}
}
