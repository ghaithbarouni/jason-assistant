# One-time setup for Jason on Windows.   cd jason-assistant\host ; .\setup.ps1
# Safe to run again: it skips what is already done.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$model = if ($env:JASON_MODEL) { $env:JASON_MODEL } else { "qwen3.5:2b" }

function Step($t) { Write-Host "`n==> $t" -ForegroundColor Cyan }

Step "Ollama (local LLM server)"
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    winget install --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements
    $env:Path += ";$env:LOCALAPPDATA\Programs\Ollama"
}
ollama pull $model
ollama pull nomic-embed-text   # embeddings for document RAG (docs/knowledge)

Step "Python environment (Python 3.11 or 3.12)"
if (-not (Test-Path .venv)) {
    py -3.11 -m venv .venv
    if (-not $?) { py -3.12 -m venv .venv }
}
& .\.venv\Scripts\python.exe -m pip install -q --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt

Step "Voices (offline Piper voices, ~180 MB)"
New-Item -ItemType Directory -Force voices | Out-Null
& .\.venv\Scripts\python.exe -m piper.download_voices --data-dir voices en_GB-alan-medium en_US-ryan-high

Step "Speech recognition model (Whisper base.en)"
$env:HF_HUB_DISABLE_SYMLINKS_WARNING = "1"
& .\.venv\Scripts\python.exe -c "from faster_whisper import WhisperModel; WhisperModel('base.en', device='cpu', compute_type='int8')"

Step "Check"
& .\.venv\Scripts\python.exe -c "from serial_bridge import SerialBridge as S; print('board:', S.autodetect_port() or 'not plugged in')"
& .\.venv\Scripts\python.exe smart_bulb.py discover

Write-Host "`nDone. Start Jason with:   .\run_jason.ps1     (or .\run_jason.ps1 --text)"
