# Start Jason on Windows. Finds the board, the bulb and the CPU core count by itself.
# Extra args pass through, e.g.  .\run_jason.ps1 --text   or   .\run_jason.ps1 --voice en-US-AndrewNeural
$env:HF_HUB_DISABLE_SYMLINKS_WARNING = "1"
$env:PYTHONIOENCODING = "utf-8"
$cores = (Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum
$threads = if ($env:JASON_THREADS) { $env:JASON_THREADS } else { $cores }
# Start Ollama if it isn't running (otherwise every LLM answer fails).
try { Invoke-RestMethod http://localhost:11434/api/tags -TimeoutSec 2 | Out-Null }
catch {
    Write-Host "Starting Ollama..."
    Start-Process ollama -ArgumentList "serve" -WindowStyle Hidden
    foreach ($i in 1..20) {
        try { Invoke-RestMethod http://localhost:11434/api/tags -TimeoutSec 1 | Out-Null; break } catch { Start-Sleep -Milliseconds 500 }
    }
}
& "$PSScriptRoot\.venv\Scripts\python.exe" "$PSScriptRoot\main.py" --threads $threads --bulb auto @args
