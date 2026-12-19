# One-command start (Windows PowerShell): creates .venv, installs, writes a
# config on first run, then starts the server. Extra arguments go to `cypher-voice`.
#   .\start.ps1                     # loopback only
#   $env:CYPHER_LOCAL_STT = "1"; .\start.ps1   # also install local speech-to-text
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$py = if ($env:PYTHON) { $env:PYTHON } else { "python" }
if (-not (Test-Path ".venv\Scripts\python.exe")) { & $py -m venv .venv }
$spec = if ($env:CYPHER_LOCAL_STT -eq "1") { ".[local-stt]" } else { "." }
& .venv\Scripts\python.exe -m pip install -q --disable-pip-version-check -e $spec
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& .venv\Scripts\python.exe -m cypher_voice init
& .venv\Scripts\python.exe -m cypher_voice @args
exit $LASTEXITCODE
