"""
main.py - Jason orchestrator.

    python main.py --mock --text            # no hardware, no mic: full demo with keyboard
    python main.py --mock                   # simulated STM32 + real microphone
    python main.py --port COM5              # real board (Windows)   /dev/ttyACM0 on Linux

Concurrent asyncio tasks:
    serial.run()        STM32 link (or simulator)
    audio.run()         mic -> VAD -> STT -> wake word  (or TextInput)
    telemetry_loop()    telemetry -> ProactiveEngine -> LLM proposal -> TTS
    utterance_loop()    user speech -> confirmation FSM / free-form chat -> commands
    watchdog_loop()     confirmation timeouts, stale-telemetry warnings
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import signal
import time

from audio_pipeline import AudioPipeline, Speaker, TextInput, Utterance
from llm_agent import LLMAgent
from proactive_engine import Condition, PendingSuggestion, ProactiveEngine, State, ConfirmationFSM, NormalizerConfig, SensorNormalizer
from rag_memory import HabitMemory
from knowledge import KnowledgeBase
from smart_bulb import WizBulb, parse_style
from serial_bridge import SerialBridge, sanitize_command

log = logging.getLogger("jason")

_ABOUT_ROOM = re.compile(r"\b(temp\w*|hot|cold|warm|humid\w*|air|gas|smell|stuffy|dark|bright|light level|room|sensor\w*)\b", re.I)
_OUTSIDE = re.compile(r"\b(outside|outdoors?|weather|forecast|tomorrow|in [A-Z][a-z]+|city|country)\b")
INSTANCE_PORT = 47391     # held while Jason runs, so a second copy can't start and answer twice

FOLLOWUP_WINDOW_S = 8.0   # after a bare "Jason", accept the next utterance without the wake word


class Jason:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.serial = SerialBridge(port=args.port, baud=args.baud, mock=args.mock)
        self.speaker = Speaker(piper_model=args.piper_model, output=args.speaker, tts=args.tts, voice=args.voice)
        self.audio = (TextInput() if args.text else
                      AudioPipeline(self.speaker, whisper_model=args.whisper, device=args.mic))
        self.llm = LLMAgent(base_url=args.base_url, model=args.model, backend=args.backend,
                            num_thread=args.threads,
                            enable_search=not args.no_search)
        self.memory = HabitMemory(args.data_dir, use_chroma=not args.no_chroma)
        if not args.no_chroma:   # document RAG over docs/knowledge/*.md (local embeddings via Ollama)
            kb = KnowledgeBase(args.base_url, args.data_dir)
            if kb.build():
                self.llm.kb = kb
        self.engine = ProactiveEngine(
            normalizer=SensorNormalizer(NormalizerConfig(ldr_inverted=args.ldr_inverted)),
            fsm=ConfirmationFSM(timeout_s=args.confirm_timeout),
        )
        self.bulb = WizBulb.from_arg(args.bulb)
        self.listen_until = 0.0
        self._tasks: list[asyncio.Task] = []
        self._dht_ok_last: bool | None = None
        self._dht_fail_count = 0
        self._board_log_t = 0.0

    # ------------------------------------------------------------------ helpers
    async def say(self, text: str) -> None:
        if text:
            await self.speaker.say(text)

    async def apply(self, commands: dict) -> dict:
        cmd = sanitize_command(commands or {})
        if cmd:
            await self.serial.set_actuators(**cmd)
            # The board's light pin stays the source of truth (telemetry "light"); the WiZ bulb mirrors it.
            if self.bulb is not None and "light" in cmd:
                log.info("🔧 tool: bulb.set(on=%s)", bool(cmd["light"]))
                asyncio.create_task(self.bulb.aset(bool(cmd["light"])))
        return cmd

    # ------------------------------------------------------------------ proactive path
    async def telemetry_loop(self) -> None:
        while True:
            frame = await self.serial.inbox.get()
            ftype = frame.get("type")
            if ftype == "error":
                log.warning("MCU error: %s", frame.get("msg"))
                continue
            if ftype != "telemetry":
                log.debug("MCU: %s", frame)
                continue
            self._report_board(frame)
            for cond in self.engine.ingest(frame):
                asyncio.create_task(self.propose(cond))

    async def propose(self, cond: Condition) -> None:
        fsm = self.engine.fsm
        if not fsm.begin_proposal():
            self.engine.monitor.rearm(cond.name)
            return
        sensors = dict(self.engine.sensors)
        trigger = cond.describe(sensors)
        try:
            if self.memory.should_suppress(cond.name, sensors):
                log.info("🤫 suppressing '%s': user habitually declines in this context", cond.name)
                self.engine.cooldown.record(cond.name, "declined")
                fsm.reset()
                return
            habits = self.memory.habits_for(cond.name, sensors)
            log.info("⚡ trigger %s — asking LLM", trigger)
            out = await self.llm.propose(trigger, sensors, habits, trigger_name=cond.name)
            log.info("LLM: %s", out.get("reason", ""))
            if out.get("guardrail"):
                log.info("🛡  guardrail: %s", out["guardrail"])
            commands = sanitize_command(out.get("commands", {}))
            if not out.get("suggest") or not commands:
                self.engine.cooldown.record(cond.name, "declined")
                fsm.reset()
                return
            p = PendingSuggestion(trigger=cond.name, condition=trigger, speech=out["speech"],
                                  commands=commands, sensors=sensors, reason=out.get("reason", ""))
            await self.say(p.speech)
            fsm.await_confirmation(p)   # start timeout after speaking finishes
        except Exception as e:  # noqa: BLE001
            log.error("proposal failed: %s", e)
            self.engine.monitor.rearm(cond.name)
            fsm.reset()

    async def resolve(self, decision: str, utterance: str | None = None, commands: dict | None = None) -> None:
        fsm = self.engine.fsm
        p = fsm.pending
        if not p:
            return
        executed = commands if commands is not None else (p.commands if decision == "accepted" else {})
        if executed:
            fsm.executing()
            await self.apply(executed)
        self.memory.log_decision(p.trigger, executed or p.commands, decision, p.sensors, utterance)
        self.engine.cooldown.record(p.trigger, decision)
        if decision in ("declined", "ignored"):
            self.engine.monitor.rearm(p.trigger)
        fsm.reset()

    # ------------------------------------------------------------------ conversational path
    async def utterance_loop(self) -> None:
        while True:
            utt: Utterance = await self.audio.utterances.get()
            in_window = time.time() < self.listen_until
            if not utt.addressed and not in_window:
                log.debug("ignored (no wake word): %r", utt.raw)
                continue
            self.listen_until = 0.0
            text = utt.command if utt.addressed else utt.raw
            if not text:
                self.listen_until = time.time() + FOLLOWUP_WINDOW_S
                await self.say("Yes?")
                continue
            try:
                if self.engine.fsm.state == State.AWAITING_CONFIRMATION:
                    await self.handle_confirmation(text)
                else:
                    await self.handle_chat(text)
            except Exception as e:  # noqa: BLE001
                log.error("handling utterance failed: %s", e)
                await self.say("Sorry, I couldn't reach my brain just now.")

    async def handle_confirmation(self, text: str) -> None:
        p = self.engine.fsm.pending
        out = await self.llm.classify_reply(p.speech, p.commands, text)
        d = out["decision"]
        log.info("✅ reply classified as %s", d)
        if d == "yes":
            await self.say(out.get("speech") or "Done.")
            await self.resolve("accepted", text)
        elif d == "no":
            await self.say(out.get("speech") or "Okay.")
            await self.resolve("declined", text)
        elif d == "modify":
            cmds = sanitize_command(out.get("commands", {}))
            await self.say(out.get("speech") or "Okay.")
            await self.resolve("modified" if cmds else "declined", text, cmds)
        else:
            if p.retries == 0:
                p.retries += 1
                p.asked_at = time.time()
                await self.say("Sorry, was that a yes or a no?")
            else:
                await self.resolve("ignored", text)

    DHT_ERRORS = {1: "no response (check wiring on D8/PF12)", 2: "timed out mid-read",
                  3: "checksum error (noise or long wire)"}

    def _report_board(self, f: dict) -> None:
        """Show what the board really reports, so spoken answers can be checked against it:
        immediately when the DHT11 starts or stops working, and a summary every 30 s."""
        ok = bool(f.get("dht_ok"))
        now = time.time()
        if ok != self._dht_ok_last:
            if ok:
                log.info("🌡  DHT11 working: %.1f °C, %d %% RH", f.get("t", 0), f.get("h", 0))
            else:
                log.warning("🌡  DHT11 read failed: %s", self.DHT_ERRORS.get(f.get("dht_err"), "unknown error"))
            self._dht_ok_last = ok
        self._frame_count = getattr(self, "_frame_count", 0) + 1
        if not ok:
            self._dht_fail_count += 1
        if now - self._board_log_t >= 30:
            self._board_log_t = now
            th = f"{f.get('t')} °C {f.get('h')} %" if ok else "DHT11 failing"
            log.info("📟 board: %s · gas %s · ldr %s · light %s fan %s · DHT11 failed %d of the last %d reads",
                     th, f.get("gas"), f.get("ldr"), f.get("light"), f.get("fan"),
                     self._dht_fail_count, self._frame_count)
            self._dht_fail_count = self._frame_count = 0

    def _direct_reading(self, text: str) -> str | None:
        """Temperature/humidity questions are answered from the latest raw board frame, word for word.
        The 2B model once said 28 °C when the board said 26.4 °C, so numbers never go through it."""
        if _OUTSIDE.search(text):
            return None
        want_t = bool(re.search(r"\b(temp\w*|hot|cold|warm|degrees?)\b", text, re.I))
        want_h = bool(re.search(r"\bhumid\w*\b", text, re.I))
        if not (want_t or want_h):
            return None
        f = self.serial.latest
        if not f.get("dht_ok"):
            return "The temperature sensor isn't giving readings right now, so I can't tell."
        parts = []
        if want_t:
            parts.append(f"{f['t']:.1f} degrees")
        if want_h:
            parts.append(f"{f['h']} percent humidity")
        return "It's " + " and ".join(parts) + " in here right now."

    def board_online(self) -> bool:
        return time.time() - self.serial.latest.get("rx_time", 0) < 5

    async def handle_chat(self, text: str) -> None:
        if not self.board_online() and _ABOUT_ROOM.search(text):
            # Without telemetry the model has nothing to read; say so plainly instead of letting it improvise.
            await self.say("I'm not connected to the sensor board right now, so I can't read the room.")
            return
        style = parse_style(text) if self.bulb is not None else None
        if style:   # colours / scenes / brightness: exact, instant, no LLM
            params, said = style
            logging.getLogger("think").info("🧭 route: light colour/scene → WiZ bulb (no LLM)")
            log.info("🔧 tool: bulb.setPilot(%s)", params)
            await self.apply({"light": 1})
            ok = await self.bulb.astyle(params)
            await self.say(f"Light set to {said}." if ok else "I couldn't reach the bulb just now.")
            return
        reading = self._direct_reading(text)
        if reading:
            await self.say(reading)
            return
        sensors = self.engine.sensors or {"note": "no telemetry yet"}
        habits = self.memory.habits_for("manual", sensors) if self.engine.sensors else ""
        out = await self.llm.chat(text, sensors, habits)
        applied = await self.apply(out.get("commands", {}))
        if applied and self.engine.sensors:
            self.memory.log_decision("manual", applied, "accepted", sensors, text)
        await self.say(out.get("speech") or ("Done." if applied else "Hmm, I'm not sure."))

    # ------------------------------------------------------------------ watchdog
    async def watchdog_loop(self) -> None:
        warned = False
        while True:
            await asyncio.sleep(1.0)
            if self.engine.fsm.timed_out():
                log.info("⌛ no reply; marking suggestion as ignored")
                await self.resolve("ignored")
            age = time.time() - self.serial.latest.get("rx_time", time.time())
            if age > 5 and not warned:
                log.warning("No telemetry for %.0fs", age)
                warned = True
            elif age <= 5:
                warned = False

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> None:
        self._tasks = [
            asyncio.create_task(self.serial.run(), name="serial"),
            asyncio.create_task(self.audio.run(), name="audio"),
            asyncio.create_task(self.telemetry_loop(), name="telemetry"),
            asyncio.create_task(self.utterance_loop(), name="utterances"),
            asyncio.create_task(self.watchdog_loop(), name="watchdog"),
        ]
        await self.llm.warmup()
        await self.serial.connected.wait()
        if self.bulb is not None:
            # Start with bulb and board agreeing, or "turn the light off" is dropped as a no-op.
            for _ in range(30):
                if "light" in self.serial.latest:
                    break
                await asyncio.sleep(0.1)
            await self.bulb.aset(bool(self.serial.latest.get("light", 0)))
        await self.say("Jason is online.")
        done, _ = await asyncio.wait(self._tasks, return_when=asyncio.FIRST_EXCEPTION)
        for t in done:
            if t.exception():
                raise t.exception()

    async def shutdown(self) -> None:
        self.serial.stop()
        self.audio.stop()
        for t in self._tasks:
            t.cancel()
        await self.llm.close()


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Jason - proactive ambient room assistant")
    ap.add_argument("--mock", action="store_true", help="simulate the STM32")
    ap.add_argument("--text", action="store_true", help="keyboard input instead of microphone")
    ap.add_argument("--port", help="serial port (auto-detect ST-LINK if omitted)")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--backend", choices=["ollama", "openai"], default="ollama",
                    help="ollama = native API (thinking off, JSON mode); openai = any /v1 endpoint")
    ap.add_argument("--base-url", default="http://localhost:11434", help="LLM server URL")
    ap.add_argument("--model", default="qwen3.5:2b")
    ap.add_argument("--threads", type=int, default=None,
                    help="CPU threads for Ollama (e.g. 4 to mimic the i5-7th gen laptop)")
    ap.add_argument("--whisper", default="base.en", help="faster-whisper model size")
    ap.add_argument("--mic", default="auto",
                    help="'auto' (Fifine K688 if present, else default mic), an index, or a name substring")
    ap.add_argument("--speaker", default="auto",
                    help="output device for piper TTS: 'auto' (laptop speakers), index, or name substring")
    ap.add_argument("--list-devices", action="store_true", help="print audio devices and exit")
    ap.add_argument("--tts", choices=["auto", "edge", "piper", "system"], default="auto",
                    help="voice engine: auto = Edge neural voice online, Piper offline, else system")
    ap.add_argument("--voice", default=None,
                    help="Edge voice (e.g. en-US-AndrewNeural) or Piper voice (e.g. en_US-ryan-high)")
    ap.add_argument("--piper-model", default=None, help="path to piper .onnx voice (else pyttsx3)")
    ap.add_argument("--data-dir", default="jason_data")
    ap.add_argument("--confirm-timeout", type=float, default=20.0)
    ap.add_argument("--ldr-inverted", action="store_true", help="LDR reads lower when darker")
    ap.add_argument("--bulb", default=None,
                    help="WiZ smart bulb IP, or 'auto' to discover; mirrors the light command")
    ap.add_argument("--no-search", action="store_true")
    ap.add_argument("--no-chroma", action="store_true", help="use built-in vector index")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--no-trace", action="store_true",
                    help="hide Jason's reasoning trace (routes, tool calls, raw LLM output)")
    return ap.parse_args()


async def amain() -> None:
    args = parse_args()
    if args.list_devices:
        from audio_pipeline import list_devices
        list_devices()
        return
    import socket
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", INSTANCE_PORT))
    except OSError:
        print("Jason is already running in another window. Stop that one first (Ctrl-C there).")
        return
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)-9s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "httpx2", "httpcore", "chromadb", "faster_whisper", "primp", "ddgs", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.no_trace:
        logging.getLogger("think").setLevel(logging.WARNING)
    jason = Jason(args)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:   # Windows: rely on KeyboardInterrupt
            pass
    runner = asyncio.create_task(jason.run())
    stopper = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if runner.done() and runner.exception():
            raise runner.exception()
    finally:
        await jason.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        print("\nBye.")
        # Audio/serial driver threads can sit in blocking native calls; every decision is already
        # committed to SQLite, so exit right away instead of waiting on them.
        import os
        os._exit(0)
