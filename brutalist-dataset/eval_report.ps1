$ErrorActionPreference='Stop'
.\.venv\Scripts\python.exe -u -m src.eval_score
if ($LASTEXITCODE -ne 0) {throw 'Render failed'}
..\apps\worker\.venv\Scripts\python.exe -m src.eval_compare
if ($LASTEXITCODE -ne 0) {throw 'Comparison failed'}
.\.venv\Scripts\python.exe -m src.eval_verify
if ($LASTEXITCODE -ne 0) {throw 'Browser checks failed'}
