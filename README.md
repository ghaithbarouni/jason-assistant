# Jason — Proactive Ambient Room Assistant

Jason watches a room through an **STM32 Nucleo-F439ZI**. A Python host on a laptop decides, using a small
local LLM plus habit memory and web search, when something in the room should change. It **speaks a
suggestion**, listens for a reply that contains the word **"Jason"** anywhere in the sentence, and drives a
light, a fan and a vent servo over USB serial. You can also ask it questions ("Jason, what's the
temperature?", "Jason, when is Barcelona's next game?").

> *"It's getting warm at 29 degrees. Want me to turn on the fan?"* — *"Yeah go ahead Jason."* — fan on, and
> the decision is remembered for next time.

This README is the full handoff document: architecture, how every module works, the current state, known
problems, and what to do next. It is written so a new session (human or Claude Code) can continue without the
earlier conversation. A PDF copy is in [docs/Jason_Architecture.pdf](docs/Jason_Architecture.pdf).

---

## 1. Current status (30 Nov 2026)

| Area | State |
|---|---|
| Firmware | Built with CMake + Ninja + xPack GCC, flashed, **verified on hardware**: 1 Hz telemetry, `ping`/`get`/`set`, bad JSON rejected. 15.6 KB flash. |
| DHT11 (temp/humidity) | **Connected and working** (24–27 °C, 70–89 % RH, 0 failed reads). Checksum-validated. |
| MQ gas, LDR | **Not connected yet** (no jumper wires). Their pins float at ~1200 / ~1030 ADC counts, so gas/darkness values are meaningless until wired. |
| Light, fan, servo | **Not owned yet.** Firmware drives the pins anyway; nothing is attached. |
| Host on Windows 10 (dev PC, i7-10th gen, 16 GB) | Runs end-to-end with mic + speakers + real board on COM3. `eval_llm.py`: **15/15 pass, median 1.7 s**. |
| Target machine | Ubuntu laptop, i5-7th gen, 8 GB DDR3 — **not migrated yet** (see §10). |
| LLM | `qwen3.5:2b` on Ollama, CPU only. Chosen to fit the 8 GB laptop. |

---

## 2. Big picture

```
┌──────────────────── STM32 Nucleo-F439ZI (firmware/) ─────────────────┐
│ DHT11  PF12 (bit-banged, TIM6 1 µs) ─┐                                │
│ MQ gas PA0  (ADC1_IN0, via divider)  ─┼─► sampler ─► JSON telemetry 1 Hz ─┐
│ LDR    PA3  (ADC1_IN3)               ─┘                                │  │ USART3 115200 8N1
│                                                                        │  │ (ST-LINK virtual COM)
│ PB0 light ◄─┐                                                          │  │ newline-delimited JSON
│ PB7 fan   ◄─┼── actuators ◄── zero-malloc JSON parser ◄── DMA RX ring ◄┼──┤
│ PE9 servo ◄─┘   (TIM1_CH1 50 Hz)                                       │  │
└────────────────────────────────────────────────────────────────────────┘  │
                                                                            │
┌─────────────────────────── Python host (host/, asyncio) ─────────────────┼──────────┐
│ serial_bridge ◄──────────────────────────────────────────────────────────┘ (--mock) │
│     │ telemetry                                          ▲ sanitize_command()      │
│     ▼                                                    │                         │
│ proactive_engine: normalize ─► hysteresis+dwell ─► cooldown ─► confirmation FSM    │
│     │ trigger                                            ▲ yes / no / modify       │
│     ▼                                                    │                         │
│ rag_memory ──habits──► llm_agent ◄──► guardrails / fixtures / web search (ddgs)    │
│ (SQLite + Chroma)       (Ollama /api/chat, JSON)                                   │
│     ▲ log decision          │ speech                                               │
│     │                       ▼                                                      │
│     └────── audio_pipeline: TTS 🔊          🎤 mic ─► VAD ─► Whisper ─► "Jason" filter │
└────────────────────────────────────────────────────────────────────────────────────┘
```

**Core idea:** the LLM is *advisory only*. It never touches the serial port. Everything it proposes goes
through deterministic guardrails and a whitelist before a command is sent, and the firmware clamps values
again. Wherever the 2B model proved unreliable (device commands, reading numbers, "next game" dates), the
answer is computed by rules and the model is skipped.

---

## 3. Repository layout

```
jason-assistant/
├── README.md                     ← this file
├── docs/
│   ├── wiring.html               wiring guide (also published as a claude.ai artifact)
│   └── Jason_Architecture.pdf    PDF copy of this README
├── firmware/
│   ├── CMakeLists.txt            build (produces jason_fw.elf / .bin / .hex)
│   ├── cmake/arm-none-eabi.cmake toolchain file
│   ├── STM32F439ZITx_FLASH.ld    hand-written linker script (2 MB flash, 192 KB RAM, 64 KB CCM)
│   ├── flash.py                  copies the .bin onto the ST-LINK USB drive
│   ├── PINOUT_AND_CUBEMX.md      pinout + CubeMX-equivalent settings
│   ├── Core/Inc, Core/Src        application code (see §4)
│   ├── Core/Startup              startup_stm32f439xx.s (from ST cmsis-device-f4)
│   └── tools/                    xPack arm-none-eabi-gcc 15.2.1, ST HAL, CMSIS (downloaded, not committed)
└── host/
    ├── main.py                   orchestrator / entry point
    ├── serial_bridge.py          serial I/O + mock board simulator
    ├── proactive_engine.py       normalizer, trigger conditions, confirmation state machine
    ├── llm_agent.py              LLM client, routing, web search, tool loop
    ├── guardrails.py             deterministic command parsing + output filters
    ├── fixtures.py               rule-based "next game / last result" answers
    ├── rag_memory.py             habit memory (SQLite + Chroma or built-in index)
    ├── prompts.py                system prompts + few-shot examples
    ├── audio_pipeline.py         mic, VAD, Whisper, wake word, TTS
    ├── eval_llm.py               scripted LLM evaluation
    ├── run_jason.ps1             Windows launcher (COM3, 4 threads)
    ├── requirements.txt
    └── jason_data/               runtime data: habits.sqlite3, chroma/ (delete to reset memory)
```

---

## 4. Firmware (`firmware/`)

### 4.1 Hardware and pins

| Function | Pin | Peripheral | Notes |
|---|---|---|---|
| DHT11 data | **PF12** (Zio D8) | GPIO open-drain + TIM6 @ 1 MHz | + to 3V3, − to GND. Module has its own pull-up. |
| MQ gas analog | **PA0** (CN10 pin 29, Zio D32) | ADC1_IN0 | MQ runs on 5 V: **A0 must go through a 10 k / 20 k divider** (5 V → 3.3 V). |
| LDR analog | **PA3** (Zio A0) | ADC1_IN3 | Module VCC to 3V3. Use `--ldr-inverted` if it reads lower in the dark. |
| Light | PB0 (LD1 green LED) | GPIO out | Relay/MOSFET later. |
| Fan | PB7 (LD2 blue LED) | GPIO out | Relay/MOSFET later. |
| Vent servo SG90 | PE9 | TIM1_CH1 PWM, 50 Hz | PSC 167, ARR 19999 → 1 µs ticks, 1000–2000 µs pulse = 0–180°. Power servo from external 5 V, common GND. |
| Host link | PD8 TX / PD9 RX | USART3, 115200 8N1 | Wired to the ST-LINK virtual COM port (COM3 on the dev PC, `/dev/ttyACM0` on Linux). |

Clock: 168 MHz SYSCLK from HSE bypass 8 MHz (ST-LINK MCO). Full wiring with pictures: [docs/wiring.html](docs/wiring.html).

### 4.2 Modules

- **`main.c`** — clock/peripheral init and a non-blocking super-loop scheduler:
  ADC every 200 ms (8× oversampled), DHT11 every 2000 ms, telemetry every 1000 ms, and a command poll every
  loop. Tracks `dht_ok` and `dht_err`.
- **`dht11.c/.h`** — bit-banged single-wire protocol, timed with TIM6 at 1 µs. Interrupts are disabled only for
  the ~4 ms read. Validates the checksum. Error codes: `0` ok, `1` no response, `2` timeout, `3` checksum.
- **`actuators.c/.h`** — light/fan GPIO and servo PWM. Clamps the angle to 0–180.
- **`json_protocol.c/.h`** — zero-heap, non-recursive parser for flat JSON objects, plus a telemetry
  formatter. Bounded buffers.
- **UART RX** — DMA1 Stream1 Channel4 in circular mode into a 256-byte ring. The main loop reads new bytes
  from the DMA counter (NDTR), so nothing is lost while the DHT11 read has interrupts off.

### 4.3 Serial protocol (newline-delimited JSON)

| Direction | Example |
|---|---|
| MCU → host, every 1 s | `{"type":"telemetry","t":26.4,"h":71,"gas":1203,"ldr":1031,"light":0,"fan":0,"servo":90,"dht_ok":1,"dht_err":0,"ms":123456}` |
| host → MCU | `{"cmd":"set","light":1,"fan":0,"servo":180}` (any subset of keys) |
| host → MCU | `{"cmd":"get"}`, `{"cmd":"ping"}` |
| MCU → host | `{"type":"ack","cmd":"set","ok":1}`, `{"type":"error","msg":"bad json"}` |

### 4.4 Build and flash

Windows (dev PC; toolchain lives in `firmware/tools/`):
```powershell
cd firmware
cmake -B build -G Ninja -DCMAKE_TOOLCHAIN_FILE=cmake/arm-none-eabi.cmake -DCMAKE_BUILD_TYPE=Release
cmake --build build
python flash.py          # finds the NOD_F439ZI drive (MBED.HTM / DETAILS.TXT) and copies jason_fw.bin
```
Ubuntu: `sudo apt install gcc-arm-none-eabi cmake ninja-build`, copy `firmware/tools/` (HAL + CMSIS) across or
re-download them, then the same commands. `flash.py` also searches `/media/<user>/`.

Toolchain facts: xPack arm-none-eabi-gcc 15.2.1, ST `cmsis-device-f4`, `stm32f4xx-hal-driver`, ARM CMSIS_5
(sparse checkout of `CMSIS/Core/Include`). `cmsis-device-f4` ships no GCC linker script, hence the
hand-written `.ld`.

---

## 5. Host (`host/`)

Python 3.11 venv, everything asyncio. Run with `.\run_jason.ps1` (Windows) or
`python main.py --port /dev/ttyACM0 --threads 4` (Linux).

### 5.1 `main.py` — orchestrator (class `Jason`)
Concurrent tasks:
1. **telemetry_loop** — reads frames from `serial_bridge` and feeds `proactive_engine.ingest()`. It calls
   `_report_board()`, which logs `🌡 DHT11 working/failed` when the state changes and a `📟 board: …` summary
   every 30 s. `board_online()` means a frame arrived in the last 5 s.
2. **listen loop** — utterances from `audio_pipeline` (or the keyboard with `--text`) → `handle_utterance`.
   This is either a reply to a pending proposal (confirmation state machine) or a chat request.
3. **proposal flow** — when the engine fires a trigger: RAG `should_suppress()` → `llm_agent.propose()` →
   speak → wait for the reply (`--confirm-timeout`, 20 s) → `classify_reply()` → send the command →
   `rag_memory.log_decision()`.

`handle_chat` routing, in order:
1. **Board offline and the question is about the room** → "I'm not connected to the sensor board right now".
2. **`_direct_reading()`** — temperature/humidity questions about *this room* are answered straight from
   `serial.latest` with no LLM (the 2B model once read 26.4 °C as 28 °C). Says "the sensor isn't giving
   readings" when `dht_ok` is 0. Skipped for other places ("temperature in Paris").
3. Otherwise → `llm_agent.chat()`.

Process guards:
- **Single-instance lock:** binds TCP port 47391. Two Jasons fighting over COM3 caused "Access denied" and
  contradictory answers.
- **Ctrl-C:** the mic runs on a daemon thread and the process ends with `os._exit(0)` (Windows otherwise hangs).
- Noisy loggers (httpx, primp, ddgs, comtypes) are silenced.

CLI flags: `--mock`, `--text`, `--port`, `--baud`, `--backend ollama|openai`, `--base-url`,
`--model` (default `qwen3.5:2b`), `--threads`, `--whisper` (default `base.en`), `--mic auto|<index>|<name>`,
`--speaker auto|default|<index>`, `--list-devices`, `--piper-model`, `--data-dir`, `--confirm-timeout`,
`--ldr-inverted`, `--no-search`, `--no-chroma`, `-v`.

### 5.2 `serial_bridge.py`
- pyserial reader thread → asyncio queue; keeps `latest` (the last telemetry frame).
- Auto-detects the ST-LINK port when `--port` is omitted.
- **`sanitize_command()`** — the safety boundary. Whitelisted keys `light` (0/1), `fan` (0/1), `servo`
  (0–180, clamped); anything else is dropped.
- `--mock` runs a simulator that slowly warms the room and cycles stuffiness and darkness, so every trigger
  can be demoed without hardware.

### 5.3 `proactive_engine.py`
- **Normalizer** — raw frame → `temp_c`, `humidity_pct`, `air_quality` 0–100, `darkness` 0–100, using an EMA
  plus calibration in `NormalizerConfig` (`gas_clean 400`, `gas_bad 2500`, `ldr_bright 300`,
  `ldr_dark 3500`). When `dht_ok` is false, temperature/humidity become `None` (or the last good value) and a
  `dht_warning` is added. The LLM is told that `null` means unknown.
- **Conditions** (`default_conditions()`), with hysteresis, dwell time and a relevance check:

  | Trigger | Enters | Exits | Only when |
  |---|---|---|---|
  | hot | temp ≥ 28.0 | < 26.5 | fan off |
  | cold | temp ≤ 18.0 | > 19.5 | fan on or vent > 30° |
  | stuffy | air ≥ 60 | < 45 | not (fan on and vent > 120°) |
  | dark | darkness ≥ 65 | < 50 | light off |
  | bright_light_waste | darkness ≤ 15 (60 s dwell) | > 25 | light on |

- **Cooldown** — each decline doubles that trigger's cooldown (5 → 10 → 20 min … max 1 h).
- **Confirmation state machine** — idle → proposing → awaiting reply → idle. Only one condition is proposed
  at a time; the others re-arm. `Condition.update` ignores `None` values.

### 5.4 `llm_agent.py`
- **Backend:** Ollama native `/api/chat` with `think:false` (Qwen's reasoning mode is slow on 2B),
  `format:"json"`, `num_ctx 4096`, `num_thread`, temperature 0.2. `warmup()` preloads the model
  (`keep_alive 30m`, 300 s timeout — the first load is slow). `--backend openai` uses any
  OpenAI-compatible server.
- **`_run_with_tools()`** — the model may return `{"tool":"web_search","query":…}`. The search budget is
  `max_searches`; when it is used up the model is told to answer with what it has (no wasted second search).
- **`propose(trigger, sensors, habits, trigger_name)`** — proactive suggestion. The prompt includes an
  `ALLOWED ACTUATORS` line. The output passes `guardrails.filter_for_trigger` → `drop_noops` →
  `scrub_unknown_values`.
- **`classify_reply()`** — yes/no via keyword regexes first (`_YES`, `_NO`). Then the LLM, but a "modify"
  only counts if `guardrails.parse_adjustment()` finds an adjustment the user actually said.
- **`chat(text, sensors, habits)`** routing, in order:
  1. **`guardrails.parse_device_command`** — "turn the fan on", "open the vent halfway" → exact command,
     instant, no LLM (`source:"rules"`).
  2. **Fixtures** — next-game / last-result questions (`fixtures.NEXT_Q` / `LAST_Q`) → dated news →
     `fixtures.answer()` (`source:"fixtures"`). Falls through if unsure.
  3. **Pre-routed web search** — when `_needs_web(text)` is true (weather/news keywords, or any factual
     question that isn't about the room, maths or Jason), search first, then call the LLM with
     `max_searches=0` and "answer from WEB CONTEXT only, don't mention room sensors; if unclear, say you're
     not sure".
  4. Plain LLM chat with sensors and habits.

  Every prompt starts with `TODAY IS <weekday date>, time HH:MM`. The model may only change devices the user
  named in the sentence. `scrub_unknown_values` removes invented temperatures/percentages, except when web
  results were used.
- **Web search (`web_search`)** — free engines rate-limit at random, so it tries in order:
  1. **news** (only for time-sensitive questions: next, today, latest, score, match, game…) via
     `news_hits()`. That runs two ddgs news queries (`"<Subject>"` and `"<Subject> match"`), merges them,
     drops anything older than 7 days (the engine ignores its own time limit) and articles that don't mention
     the subject. Snippets are grouped as `PUBLISHED TODAY` / `OLDER ARTICLES`, and `_pin_dates()` rewrites
     "tomorrow" or "on Wednesday" into real dates tagged (TODAY / already happened / upcoming).
  2. ddgs `auto` on the full question.
  3. google, yandex, bing on `_keywords(question)` (filler and possessives removed).
  4. Wikipedia — **only if the `JASON_WIKI_CONTACT` env var is set** (Wikimedia requires contact info in the
     User-Agent; the user's email is deliberately not used).
  5. Nothing found → `NO RESULTS… do not answer from memory`.

### 5.5 `guardrails.py`
Deterministic code around the 2B model's known failure modes:
- `TRIGGER_KEYS` / `TRIGGER_VALUES` — which actuator and value each trigger may use: dark → light 1;
  bright_light_waste → light 0; hot/stuffy → fan 1 and vent ≥ 45; cold → fan 0 and vent ≤ 45.
- `parse_device_command()` — full device-command parser (on/off, open/close, halfway, degrees, several
  devices in one sentence).
- `parse_adjustment()` — "yes but only the fan", "open it a bit more".
- `filter_for_trigger()`, `drop_noops()` (removes commands that match the current state),
  `scrub_unknown_values()`, `describe()` (spoken summary of a command), `DEVICE_WORDS`.

### 5.6 `fixtures.py`
Rule-based answers to "when is X's next game?" and "how did X do in their last match?". Each news article
becomes an `Event(day, opponent, score, published, outcome)`:
- opponent from `A vs B`, `face/against/host X`, or a scoreline `A 1-1 B`;
- date from today/tomorrow/weekday words relative to the publish date (a preview with no date = the publish
  date);
- outcome (won/lost/drew) from the scoreline or from wording ("stunned 2-1 by", "beat").

The next game is the earliest event from today onward (it also mentions the one after). The last result is
the latest finished event; reports of the same game are merged and dated by the earliest one. Returns `None`
when unsure, so the LLM path runs.

### 5.7 `rag_memory.py` — habit memory
- SQLite table `decisions` (ts, trigger, action_key such as `fan=1,servo=90`, commands, decision
  accepted/declined/modified/ignored, sensors JSON, utterance).
- Vector index: ChromaDB if installed, otherwise a built-in index over a 7-number feature vector (temperature,
  humidity, air, darkness, time of day as sin/cos ×1.5, weekend flag). Missing sensors use neutral values.
- `habits_for()` builds a text block for the prompt with a distance-weighted acceptance rate.
  `should_suppress()` stays silent *without calling the LLM* when there are ≥ 3 samples and < 20 % acceptance.

### 5.8 `audio_pipeline.py`
- **Mic:** `resolve_input_device("auto")` prefers a **Fifine K688** (ranked MME > DirectSound > WASAPI),
  otherwise the default mic. It captures at the native rate (usually 48 kHz) on a daemon thread and resamples
  to 16 kHz.
- **VAD:** webrtcvad cuts speech segments.
- **ASR:** faster-whisper `base.en`, **forced to CPU** with int8 and 4 threads (CUDA attempts crashed:
  `cublas64_12.dll` missing).
- **Wake word in text:** a segment is used only if the transcript contains "Jason" (or a common
  mis-transcription) *anywhere*: "turn it off Jason" → `turn it off`. A bare "Jason" opens an 8 s
  follow-up window.
- **TTS:** piper if `--piper-model` is given; otherwise pyttsx3 **rendered in a subprocess** to a WAV (SAPI
  COM deadlocked in-process), then played with `sounddevice` on the chosen output. `--speaker auto` picks the
  built-in "Speakers" device. Console streams are set to UTF-8 (emoji in logs crashed cp1252).

### 5.9 `prompts.py`
`PROACTIVE_SYSTEM` / `PROACTIVE_FEWSHOT`, `CONFIRM_SYSTEM`, `CHAT_SYSTEM` / `CHAT_FEWSHOT`, and `SENSOR_DOC`
(explains each field; `null` = sensor not connected → say unknown, never guess). All outputs are one JSON
object: `{"action":…, "commands":{…}, "speech":"…"}`.

### 5.10 `eval_llm.py`
Scripted cases for propose / confirm / chat with exact-value checks. Writes `eval_results.jsonl`.
```powershell
.venv\Scripts\python.exe eval_llm.py --threads 4              # scripted (15 cases)
.venv\Scripts\python.exe eval_llm.py --live --port COM3        # forces every trigger on real readings
```
Last result: **15/15, median 1.7 s, worst ~21 s** (first call / web search).

---

## 6. Setup from scratch

**Use the scripts** (they install everything, download the voices and the Whisper model, and check the
board and bulb):

| | One-time setup | Start Jason |
|---|---|---|
| Ubuntu / Linux | `cd host && bash setup.sh` (then log out/in once for serial access) | `bash run_jason.sh` |
| Windows | `cd host; .\setup.ps1` | `.\run_jason.ps1` |

The run scripts set the environment variables, start Ollama if needed, use the number of physical CPU cores for
the LLM, auto-detect the board (ST vendor id 0x0483 → COM3 / `/dev/ttyACM0`) and find the WiZ bulb
(`--bulb auto`). Extra arguments pass through (`--text`, `--tts piper`, `--voice en-US-AndrewNeural`).

**Voice** (`--tts auto`, the default): Edge neural voice `en-GB-RyanNeural` when online (free, via
`edge-tts`, ~1 s per sentence) → Piper `en_GB-alan-medium` offline (`host/voices/`, ~0.1 s per sentence) →
pyttsx3 as a last resort. Samples of each are in `docs/voice_samples/`.

**Smart bulb** (`host/smart_bulb.py`): WiZ local UDP API on port 38899 (WiZ app → Settings → Security →
Allow local communication). The bulb is remembered by **MAC** in `jason_data/bulb.json`
(currently `<bulb-mac>`); its IP is found by broadcast at start and again whenever a command gets no reply,
so a new network or a new DHCP address doesn't matter.

Manual setup, if you can't use the scripts:

```powershell
# LLM
ollama pull qwen3.5:2b

# Host
cd jason-assistant/host
py -3.11 -m venv .venv            # 3.11/3.12: faster-whisper and chromadb lag behind newer Pythons
.venv\Scripts\activate            # Linux: source .venv/bin/activate
pip install -r requirements.txt
```
Linux extras: `sudo apt install espeak-ng libportaudio2`, and add yourself to `dialout` for the serial port.
Optional nicer voice: [piper](https://github.com/rhasspy/piper) + `--piper-model en_US-lessac-medium.onnx`.

## 7. Running

```powershell
.\run_jason.ps1                   # real board on COM3, mic + speakers, 4 LLM threads
.\run_jason.ps1 --text            # type instead of speaking
python main.py --mock --text      # no hardware, no mic
python main.py --list-devices     # audio device indices
```
Speak sentences containing "Jason": "Jason, what's the temperature?", "turn the fan on Jason",
"Jason, will it rain tomorrow?", "Jason, when is Barcelona's next game?". Lines without "Jason" are ignored.

**Only one Jason may run at a time** (the instance lock enforces this). Stop with Ctrl-C.

---

## 8. Design decisions worth keeping

1. **The LLM never writes to the board.** `sanitize_command` on the host + clamping in firmware.
2. **Rules first, LLM last.** Device commands, room readings, yes/no replies and sports fixtures are computed
   deterministically; the 2B model handles only open-ended language.
3. **Ground the model:** today's date in every prompt, dated and labelled search results, "say you're not
   sure" instructions, scrubbing of invented numbers.
4. **Don't nag:** hysteresis + dwell + doubling cooldown + RAG suppression + one proposal at a time.
5. **Privacy:** nothing personal goes to external services (search queries are only the user's question;
   Wikipedia is opt-in with a contact of the user's choosing).
6. **Text-domain wake word** (Whisper transcript contains "Jason") instead of an audio wake-word model:
   no training needed, and it allows mid-sentence use. openWakeWord is the alternative if CPU becomes tight.

## 9. Known issues and limitations

| Issue | Detail / workaround |
|---|---|
| 2B model reasoning | Can still mix up facts in open web answers ("won" vs "lost"). Mitigated by rules; a 4B model would help but may be too slow on the laptop. `gemma4:e2b` was tested and was worse. |
| Free search is flaky | Results vary run to run; sometimes few articles, so fixtures fall back to the LLM (~20 s). |
| Fixtures coverage | Football-style "A vs B" only. A game can be dated a day late if only next-day reports are found. Last results without a recognisable score aren't found. |
| Speech vs commands | In proposals the model sometimes *mentions* an action it doesn't send (says vent, sends only fan). |
| Room descriptions | Sometimes inaccurate ("dim at 30 %" when darkness is 23; vent at 90° called "off"). |
| Gas/LDR uncalibrated | Not wired yet; floating inputs. Calibrate `NormalizerConfig` once wired. |
| DHT11 accuracy | ±2 °C / ±5 % RH by spec. Compare against a reference after 5 min untouched (hands and breath skew it). |
| Shell patching gotcha | Writing Python with `\b` / `\1` through bash heredocs produced literal control characters (0x08, 0x01) in `llm_agent.py`. Use an editor or the Edit tool for regex code; check with `python -c "print(any(ord(c)<9 for c in open('llm_agent.py',encoding='utf-8').read()))"`. |

## 10. Next steps

1. **Wire gas + LDR** when jumper cables arrive (divider on MQ A0!). Record gas in fresh air and near a source,
   and LDR in bright/dark rooms; set `gas_clean/gas_bad/ldr_bright/ldr_dark`. Then run
   `eval_llm.py --live --port COM3`.
2. **Proposal consistency:** make `speech` be generated from the final commands (`guardrails.describe`) or
   validate that every device mentioned in speech is in `commands`.
3. **Room descriptions:** have `_direct_reading` cover darkness, air quality and device states the same way it
   covers temperature/humidity.
4. **Move to the Ubuntu laptop:** install Ollama + `qwen3.5:2b`; apt `gcc-arm-none-eabi cmake ninja-build
   espeak-ng libportaudio2`; `dialout` group; copy `firmware/tools/` (HAL/CMSIS); recreate the venv; port
   `run_jason.ps1` to a shell script (`--port /dev/ttyACM0 --threads 4`). Measure latency on the i5-7th gen /
   8 GB and drop Whisper to `tiny.en` or the threads if needed.
5. **Actuators:** relay/MOSFET modules for light and fan, SG90 on an external 5 V supply.

## 11. Troubleshooting

| Symptom | Fix |
|---|---|
| `COM3: Access denied` | Another Jason or serial monitor is open. Close it (the instance lock prevents a second Jason). |
| `dht_ok:0` / `dht_err` 1 or 2 | Check 3V3, GND and the data wire on PF12; err 3 = checksum (loose contact). |
| Servo jitters | External 5 V for the servo, common GND. |
| First answer very slow / timeout | Model loading; warm-up allows 300 s. Is `ollama serve` running? |
| Whisper CUDA error | Already forced to CPU; check `audio_pipeline` wasn't changed. |
| Jason never reacts | Say "Jason" in the sentence; check `--mic` (`--list-devices`); try `--whisper small.en`. |
| Ctrl-C hangs | Should be fixed (daemon mic thread + `os._exit`); otherwise close the terminal. |

## 12. Related projects
None combine proactive, sensor-triggered suggestions with an MCU and habit memory, but they're useful
references:

| Project | Overlap |
|---|---|
| [Summ400/voice-assistant-stm32](https://github.com/Summ400/voice-assistant-stm32) | Voice → LLM → STM32 via MQTT |
| [amiiinoooo/smart-house-stm32](https://github.com/amiiinoooo/smart-house-stm32) | Same MCU (F439) + Ollama via n8n/ESP8266 |
| [Pigbr/floating-island-environmental-monitoring](https://github.com/Pigbr/floating-island-environmental-monitoring) | STM32 sensor node with a rule engine |
| [ThePrakashV/ai-assistant](https://github.com/ThePrakashV/ai-assistant) | Wake word + Whisper + Piper + Ollama + agents |
| [mraull1108/AI-Local-Assistant](https://github.com/mraull1108/AI-Local-Assistant) | Ollama/Qwen + Whisper + Piper |
| [pranathigadhanki-alt/ms-notify](https://github.com/pranathigadhanki-alt/ms-notify) | Local voice assistant with Ollama RAG |
| [dscripka/openWakeWord](https://github.com/dscripka/openWakeWord) | Audio-domain wake word alternative |
| [home-assistant/core](https://github.com/home-assistant/core) | Reference home automation; its Assist pipeline is passive, not proactive |
