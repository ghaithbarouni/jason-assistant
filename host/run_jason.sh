#!/usr/bin/env bash
# Start Jason on Linux. Finds the board, the bulb and the CPU core count by itself.
# Extra arguments pass through, e.g.:
#   bash run_jason.sh --text                 type instead of speaking
#   bash run_jason.sh --tts piper            offline voice only
#   bash run_jason.sh --voice en-US-AndrewNeural
set -euo pipefail
cd "$(dirname "$0")"

# --- environment ---------------------------------------------------------------
export HF_HUB_DISABLE_SYMLINKS_WARNING=1
export PYTHONIOENCODING=utf-8
# Physical cores (an i5-7200U has 2 cores / 4 threads). Using physical cores for the LLM is fastest.
CORES=$(lscpu -p=core 2>/dev/null | grep -v '^#' | sort -u | wc -l)
[ "${CORES:-0}" -ge 1 ] || CORES=$(nproc)
export JASON_THREADS="${JASON_THREADS:-$CORES}"
export OMP_NUM_THREADS="$JASON_THREADS"

# --- Ollama must be running ---------------------------------------------------------
if ! curl -s http://localhost:11434/api/tags >/dev/null; then
    echo "Starting Ollama..."
    (ollama serve >/dev/null 2>&1 &)
    for _ in $(seq 1 20); do curl -s http://localhost:11434/api/tags >/dev/null && break; sleep 0.5; done
fi

# --- board permission hint ------------------------------------------------------------
if ls /dev/ttyACM* >/dev/null 2>&1 && ! [ -w "$(ls /dev/ttyACM* | head -1)" ]; then
    echo "No permission for the board's serial port: run setup.sh, then log out and back in."
fi

exec .venv/bin/python main.py --threads "$JASON_THREADS" --bulb auto "$@"
