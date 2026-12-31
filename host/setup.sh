#!/usr/bin/env bash
# One-time setup for Jason on Ubuntu / Debian (also works on most Linux).
#   cd jason-assistant/host && bash setup.sh
# Safe to run again: it skips what is already done.
set -euo pipefail
cd "$(dirname "$0")"
MODEL="${JASON_MODEL:-qwen3.5:2b}"

step() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

step "System packages (audio, voice, serial, Python)"
sudo apt-get update -qq
sudo apt-get install -y python3 python3-venv python3-dev libportaudio2 libsndfile1 espeak-ng curl

step "Serial port permission (board on /dev/ttyACM0)"
if ! id -nG "$USER" | grep -qw dialout; then
    sudo usermod -aG dialout "$USER"
    echo "Added $USER to 'dialout'. LOG OUT AND BACK IN once for this to take effect."
else
    echo "Already in dialout."
fi

step "Ollama (local LLM server)"
if ! command -v ollama >/dev/null; then
    curl -fsSL https://ollama.com/install.sh | sh
fi
if ! curl -s http://localhost:11434/api/tags >/dev/null; then
    (ollama serve >/dev/null 2>&1 &) ; sleep 3
fi
ollama pull "$MODEL"
ollama pull nomic-embed-text   # embeddings for document RAG (docs/knowledge)

step "Python environment"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt

step "Voices (offline Piper voices, ~180 MB)"
mkdir -p voices
.venv/bin/python -m piper.download_voices --data-dir voices en_GB-alan-medium en_US-ryan-high

step "Speech recognition model (Whisper base.en, ~150 MB)"
.venv/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('base.en', device='cpu', compute_type='int8')"

step "Check"
.venv/bin/python -c "import sounddevice as sd; print('audio devices:', len(sd.query_devices()))"
.venv/bin/python -c "from serial_bridge import SerialBridge as S; print('board:', S.autodetect_port() or 'not plugged in')"
.venv/bin/python smart_bulb.py discover || true

echo
echo "Done. Start Jason with:   bash run_jason.sh        (or: bash run_jason.sh --text)"
