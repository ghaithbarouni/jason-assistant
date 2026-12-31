"""
audio_pipeline.py - Microphone -> VAD -> STT -> wake-word extraction, plus TTS.

Pipeline
--------
  sounddevice (16 kHz mono int16, 30 ms frames)
      -> webrtcvad speech/non-speech per frame
      -> utterance segmenter (pre-roll + hangover)
      -> faster-whisper transcription
      -> WakeWordExtractor: "Jason" may appear ANYWHERE in the sentence
           "turn it on Jason"         -> "turn it on"
           "hey Jason, what's the temp" -> "what's the temp"
           "yeah jayson sure"           -> "yeah sure"
      -> asyncio.Queue[Utterance]

While Jason is speaking, mic input is muted (half-duplex) to avoid self-triggering.

`TextInput` is a drop-in replacement that reads typed lines from stdin (--text),
useful for demos or machines without a microphone.
"""
from __future__ import annotations

import asyncio
import collections
import os
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

log = logging.getLogger("audio")

# Windows consoles default to cp1252, which can't print the emoji used in logs.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

SAMPLE_RATE = 16000
FRAME_MS = 30
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000


# --------------------------------------------------------------------------- wake word
@dataclass
class Utterance:
    raw: str             # full transcript
    command: str         # transcript with the wake word removed
    addressed: bool      # True if the wake word was present


class WakeWordExtractor:
    """Text-domain wake word spotting, tolerant of common Whisper misspellings."""

    VARIANTS = ["jason", "jayson", "jaysen", "jaison", "jasen", "jacen", "json", "jase on", "j son"]

    def __init__(self, wake_word: str = "jason") -> None:
        alts = sorted({wake_word.lower(), *self.VARIANTS}, key=len, reverse=True)
        pattern = "|".join(re.escape(a).replace(r"\ ", r"\s?") for a in alts)
        # word-bounded, optionally preceded by "hey/ok/okay" and followed by punctuation
        self._re = re.compile(
            rf"(?:\b(?:hey|hi|ok|okay|yo)[\s,]+)?\b(?:{pattern})\b[\s,.!?:;]*",
            re.IGNORECASE,
        )

    def extract(self, text: str) -> Utterance:
        text = text.strip()
        if not self._re.search(text):
            return Utterance(text, text, False)
        cmd = self._re.sub(" ", text)
        cmd = re.sub(r"\s+", " ", cmd).strip(" ,.;:")
        return Utterance(text, cmd, True)


# --------------------------------------------------------------------------- TTS
VOICES_DIR = Path(__file__).with_name("voices")
DEFAULT_EDGE_VOICE = "en-GB-RyanNeural"        # free Microsoft neural voice (needs internet)
DEFAULT_PIPER_VOICE = "en_GB-alan-medium"      # free offline neural voice, fast on any CPU


class Speaker:
    """Text-to-speech with fallbacks, so Jason always has a voice:

    edge   - Microsoft Edge neural voices via edge-tts: most natural, free, needs internet.
    piper  - Piper neural voices: offline, ~0.3 s per sentence on an i5, works on Windows and Linux.
    system - pyttsx3 (SAPI on Windows, espeak-ng on Linux): robotic, last resort.

    tts="auto" tries edge -> piper -> system per sentence; a failed engine is skipped from then on
    (edge is retried after 2 minutes, in case the internet comes back).
    """

    def __init__(self, piper_model: Optional[str] = None, output: Optional[str] = "auto",
                 tts: str = "auto", voice: Optional[str] = None) -> None:
        self.output = output
        self.tts = tts
        self.edge_voice = voice if voice and "Neural" in voice else DEFAULT_EDGE_VOICE
        self.piper_model = piper_model or str(VOICES_DIR / f"{(voice if voice and 'Neural' not in voice else DEFAULT_PIPER_VOICE)}.onnx")
        self._piper = None            # loaded PiperVoice
        self._edge_down_until = 0.0
        self._announced = None
        self._engine = None
        self._engine_failed = False
        self.speaking = threading.Event()
        # SAPI (pyttsx3 on Windows) is COM-based and must stay on one thread.
        from concurrent.futures import ThreadPoolExecutor
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tts")
        self._device = None
        self._device_resolved = False

    def _out_device(self) -> Optional[int]:
        if not self._device_resolved:
            try:
                self._device = resolve_output_device(self.output)
                import sounddevice as sd
                name = sd.query_devices(self._device)["name"] if self._device is not None else "system default"
                log.info("🔈 Speaker: %s", name)
            except Exception as e:  # noqa: BLE001
                log.warning("output device lookup failed (%s); using default", e)
            self._device_resolved = True
        return self._device

    def _speak_blocking(self, text: str) -> None:
        self.speaking.set()
        try:
            print(f"\n🔊 Jason: {text}\n", flush=True)
            order = {"auto": ["edge", "piper", "system"], "edge": ["edge", "piper", "system"],
                     "piper": ["piper", "system"], "system": ["system"]}.get(self.tts, ["system"])
            for engine in order:
                audio = getattr(self, f"_render_{engine}")(text)
                if audio is not None:
                    if self._announced != engine:
                        log.info("🗣 voice: %s", {"edge": f"Edge {self.edge_voice}",
                                                  "piper": f"Piper {Path(self.piper_model).stem}",
                                                  "system": "system (pyttsx3)"}[engine])
                        self._announced = engine
                    self._play(*audio)
                    return
        except Exception as e:  # noqa: BLE001
            log.error("TTS failed: %s", e)
        finally:
            self.speaking.clear()

    # Each _render_* returns (samples, sample_rate) or None if that engine can't be used.
    def _render_edge(self, text: str):
        if time.time() < self._edge_down_until:
            return None
        try:
            import edge_tts
            import soundfile as sf
            import io

            async def fetch() -> bytes:
                buf = bytearray()
                async for chunk in edge_tts.Communicate(text, self.edge_voice).stream():
                    if chunk["type"] == "audio":
                        buf += chunk["data"]
                return bytes(buf)
            mp3 = asyncio.run(asyncio.wait_for(fetch(), timeout=10))
            data, sr = sf.read(io.BytesIO(mp3), dtype="float32")
            return data, sr
        except Exception as e:  # noqa: BLE001
            log.warning("Edge voice unavailable (%s); using offline voice", type(e).__name__)
            self._edge_down_until = time.time() + 120
            return None

    def _render_piper(self, text: str):
        if self._piper is False:
            return None
        try:
            if self._piper is None:
                from piper import PiperVoice
                self._piper = PiperVoice.load(self.piper_model)
            import numpy as np
            chunks = list(self._piper.synthesize(text))
            if not chunks:
                return None
            data = np.concatenate([c.audio_float_array for c in chunks])
            return data, chunks[0].sample_rate
        except Exception as e:  # noqa: BLE001
            log.warning("Piper voice unavailable (%s: %s); run the setup script to download voices",
                        type(e).__name__, e)
            self._piper = False
            return None

    def _render_system(self, text: str):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            wav_path = f.name
        if not self._render_pyttsx3(text, wav_path):
            return None
        import soundfile as sf
        data, sr = sf.read(wav_path, dtype="float32")
        try:
            os.remove(wav_path)
        except OSError:
            pass
        return data, sr

    def _play(self, data, sr: int) -> None:
        import sounddevice as sd
        sd.play(data, sr, device=self._out_device(), blocking=True)

    def _render_pyttsx3(self, text: str, wav_path: str) -> bool:
        """Render to a WAV file so we can choose the output device (pyttsx3 can't).

        Runs in a child process: SAPI COM objects created off the main thread deadlock
        when Python garbage-collects them on the asyncio thread."""
        if self._engine_failed:
            return False
        script = ("import sys,pyttsx3;e=pyttsx3.init();e.setProperty('rate',175);"
                  "e.save_to_file(sys.stdin.read(),sys.argv[1]);e.runAndWait()")
        try:
            subprocess.run([sys.executable, "-c", script, wav_path], input=text.encode("utf-8"),
                           check=True, capture_output=True, timeout=30)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("pyttsx3 unavailable (%s); TTS will print only", e)
            self._engine_failed = True
            return False

    def _play_wav(self, wav_path: str) -> None:
        import numpy as np
        import sounddevice as sd
        import wave

        with wave.open(wav_path, "rb") as w:
            ch, width, sr = w.getnchannels(), w.getsampwidth(), w.getframerate()
            raw = w.readframes(w.getnframes())
        dtype = {1: np.uint8, 2: np.int16, 4: np.int32}[width]
        data = np.frombuffer(raw, dtype=dtype)
        if ch > 1:
            data = data.reshape(-1, ch)
        sd.play(data, sr, device=self._out_device(), blocking=True)
        try:
            import os
            os.remove(wav_path)
        except OSError:
            pass

    async def say(self, text: str) -> None:
        await asyncio.get_running_loop().run_in_executor(self._pool, self._speak_blocking, text)


# --------------------------------------------------------------------------- device selection
PREFERRED_MICS = ("fifine", "k688")


def list_devices() -> None:
    import sounddevice as sd
    apis = sd.query_hostapis()
    for i, d in enumerate(sd.query_devices()):
        kind = ("in " if d["max_input_channels"] else "   ") + ("out" if d["max_output_channels"] else "   ")
        print(f"[{i:2}] {kind}  {d['name']}  ({apis[d['hostapi']]['name']}, {int(d['default_samplerate'])} Hz)")
    print(f"default in/out: {sd.default.device}")


def resolve_input_device(spec: Optional[str]) -> tuple[Optional[int], str, int]:
    """spec: None/'auto' -> Fifine K688 if plugged in, else system default mic;
    an integer index; or a case-insensitive name substring."""
    import sounddevice as sd
    devices = sd.query_devices()
    apis = sd.query_hostapis()

    def candidates(words: tuple[str, ...]) -> list[int]:
        hits = [i for i, d in enumerate(devices)
                if d["max_input_channels"] > 0 and any(w in d["name"].lower() for w in words)]
        # On Windows the same mic appears once per host API; MME/DirectSound resample
        # reliably, WASAPI is the next choice.
        rank = {"MME": 0, "Windows DirectSound": 1, "Windows WASAPI": 2}
        return sorted(hits, key=lambda i: rank.get(apis[devices[i]["hostapi"]]["name"], 3))

    idx: Optional[int] = None
    if spec and spec != "auto":
        if spec.isdigit():
            idx = int(spec)
        else:
            found = candidates((spec.lower(),))
            if not found:
                raise RuntimeError(f"No input device matching '{spec}'. Run with --list-devices.")
            idx = found[0]
    else:
        found = candidates(PREFERRED_MICS)
        if found:
            idx = found[0]
        else:
            log.info("Fifine K688 not found; using the default microphone")
    info = sd.query_devices(idx, "input")
    return idx, info["name"], int(info["default_samplerate"])


def resolve_output_device(spec: Optional[str]) -> Optional[int]:
    """'auto' -> the laptop's built-in speakers (Realtek/Conexant/etc. "Speakers"), regardless of
    which device Windows has as default (e.g. a USB headset or the K688 headphone jack).
    'default' -> whatever Windows uses."""
    import sounddevice as sd
    devices = sd.query_devices()
    apis = sd.query_hostapis()
    rank = {"MME": 0, "Windows DirectSound": 1, "Windows WASAPI": 2}
    outs = sorted((i for i, d in enumerate(devices) if d["max_output_channels"] > 0),
                  key=lambda i: rank.get(apis[devices[i]["hostapi"]]["name"], 3))
    if spec == "default":
        return None
    if spec in (None, "auto"):
        builtin = ("realtek", "conexant", "intel", "smart sound", "high definition audio", "cirrus")
        for i in outs:
            n = devices[i]["name"].lower()
            if "speaker" in n and any(b in n for b in builtin):
                return i
    if spec and spec != "auto":
        if spec.isdigit():
            return int(spec)
        for i in outs:
            if spec.lower() in devices[i]["name"].lower():
                return i
        raise RuntimeError(f"No output device matching '{spec}'")
    default_out = sd.default.device[1]
    if default_out is not None and default_out >= 0:
        if not any(w in devices[default_out]["name"].lower() for w in PREFERRED_MICS):
            return None   # use the default
    for i in outs:
        if "speaker" in devices[i]["name"].lower():
            return i
    return None


# --------------------------------------------------------------------------- microphone + STT
class AudioPipeline:
    def __init__(
        self,
        speaker: Speaker,
        whisper_model: str = "base.en",
        device: Optional[str] = None,
        vad_aggressiveness: int = 2,
        wake_word: str = "jason",
    ) -> None:
        self.speaker = speaker
        self.whisper_model_name = whisper_model
        self.device = device
        self.vad_level = vad_aggressiveness
        self.wake = WakeWordExtractor(wake_word)
        self.utterances: asyncio.Queue[Utterance] = asyncio.Queue()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop = threading.Event()

    async def run(self) -> None:
        # A daemon thread (not asyncio.to_thread): the executor's threads are joined at shutdown,
        # so a mic thread blocked in the audio driver would make Ctrl-C hang.
        self._loop = asyncio.get_running_loop()
        done: asyncio.Future = self._loop.create_future()

        def target() -> None:
            try:
                self._worker()
                self._loop.call_soon_threadsafe(done.set_result, None)
            except BaseException as e:  # noqa: BLE001
                self._loop.call_soon_threadsafe(done.set_exception, e)

        threading.Thread(target=target, name="mic", daemon=True).start()
        await done

    def stop(self) -> None:
        self._stop.set()

    def _worker(self) -> None:
        import numpy as np
        import sounddevice as sd
        import webrtcvad
        from faster_whisper import WhisperModel

        log.info("Loading Whisper model '%s'...", self.whisper_model_name)
        # CPU on purpose: "auto" picks an NVIDIA GPU even when the CUDA runtime isn't installed,
        # and the target Ubuntu laptop has no GPU. int8 base.en is fast enough on 4 threads.
        model = WhisperModel(self.whisper_model_name, device="cpu", compute_type="int8", cpu_threads=4)
        vad = webrtcvad.Vad(self.vad_level)

        frames_q: "collections.deque[bytes]" = collections.deque()
        cv = threading.Condition()

        dev_index, dev_name, native_sr = resolve_input_device(self.device)
        log.info("🎙  Mic: [%s] %s @ %d Hz (resampled to 16 kHz)", dev_index, dev_name, native_sr)
        pending = np.zeros(0, dtype=np.float32)

        def callback(indata, _frames, _time, status):
            nonlocal pending
            if status:
                log.debug("audio status: %s", status)
            mono = indata.mean(axis=1) if indata.ndim > 1 else indata
            if native_sr != SAMPLE_RATE:   # linear-interp resample, fine for speech/VAD
                n_out = int(round(len(mono) * SAMPLE_RATE / native_sr))
                mono = np.interp(np.linspace(0, len(mono) - 1, n_out), np.arange(len(mono)), mono)
            pending = np.concatenate([pending, mono.astype(np.float32)])
            with cv:
                while len(pending) >= FRAME_SAMPLES:
                    chunk, pending = pending[:FRAME_SAMPLES], pending[FRAME_SAMPLES:]
                    frames_q.append((np.clip(chunk, -1, 1) * 32767).astype(np.int16).tobytes())
                cv.notify()

        pre_roll = collections.deque(maxlen=10)       # 300 ms before speech onset
        hangover_frames = 25                          # 750 ms of silence ends utterance
        max_frames = int(15_000 / FRAME_MS)           # 15 s hard cap
        voiced: list[bytes] = []
        in_speech = False
        silence = 0

        with sd.InputStream(
            samplerate=native_sr, blocksize=int(native_sr * FRAME_MS / 1000), channels=1,
            dtype="float32", device=dev_index, callback=callback,
        ):
            log.info("🎙  Listening (say 'Jason' anywhere in a sentence)")
            while not self._stop.is_set():
                with cv:
                    while not frames_q:
                        cv.wait(0.5)
                        if self._stop.is_set():
                            return
                    frame = frames_q.popleft()

                if self.speaker.speaking.is_set():   # half-duplex: ignore our own voice
                    voiced.clear(); pre_roll.clear(); in_speech = False
                    continue
                if len(frame) != FRAME_SAMPLES * 2:
                    continue

                is_speech = vad.is_speech(frame, SAMPLE_RATE)
                if not in_speech:
                    pre_roll.append(frame)
                    if is_speech:
                        in_speech, silence = True, 0
                        voiced = list(pre_roll)
                    continue

                voiced.append(frame)
                silence = 0 if is_speech else silence + 1
                if silence >= hangover_frames or len(voiced) >= max_frames:
                    in_speech = False
                    pre_roll.clear()
                    if len(voiced) - silence < 8:     # < 240 ms of speech: noise
                        continue
                    audio = np.frombuffer(b"".join(voiced), dtype=np.int16).astype(np.float32) / 32768.0
                    segments, _ = model.transcribe(
                        audio, language="en", beam_size=1, vad_filter=False,
                        initial_prompt="Jason, turn on the fan. Yes Jason. No thanks Jason.",
                    )
                    text = " ".join(s.text for s in segments).strip()
                    if text:
                        utt = self.wake.extract(text)
                        log.info("STT: %r (addressed=%s)", text, utt.addressed)
                        asyncio.run_coroutine_threadsafe(self.utterances.put(utt), self._loop)


class TextInput:
    """Keyboard stand-in for AudioPipeline (same `utterances` queue interface)."""

    def __init__(self, wake_word: str = "jason") -> None:
        self.wake = WakeWordExtractor(wake_word)
        self.utterances: asyncio.Queue[Utterance] = asyncio.Queue()

    async def run(self) -> None:
        print("⌨  Text mode: type sentences containing 'Jason' (e.g. 'yes Jason', 'Jason what's the temperature').")
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                await asyncio.sleep(0.5)
                continue
            if line.strip():
                await self.utterances.put(self.wake.extract(line))

    def stop(self) -> None:
        pass
