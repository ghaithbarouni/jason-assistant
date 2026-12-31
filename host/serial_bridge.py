"""
serial_bridge.py - Async newline-delimited JSON link to the STM32.

* Real mode: pyserial in a worker thread, auto-reconnect with backoff, auto-detect ST-LINK VCP.
* Mock mode (--mock): a simulated room whose sensors drift and react to actuator commands,
  so the whole stack can be demoed without hardware.

Incoming frames are put on `self.inbox` (asyncio.Queue of dicts). The latest telemetry
frame is always available as `self.latest`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from typing import Any, Optional

log = logging.getLogger("serial")

ALLOWED_KEYS = {"light", "fan", "servo"}


def sanitize_command(cmd: dict[str, Any]) -> dict[str, Any]:
    """Whitelist & clamp actuator fields. Never forward raw LLM output to hardware."""
    out: dict[str, Any] = {}
    for k, v in cmd.items():
        if k not in ALLOWED_KEYS or v is None:
            continue
        if k in ("light", "fan"):
            if isinstance(v, str):
                v = v.strip().lower() in ("1", "on", "true", "yes")
            out[k] = 1 if bool(v) else 0
        elif k == "servo":
            try:
                out[k] = max(0, min(180, int(float(v))))
            except (TypeError, ValueError):
                continue
    return out


class SerialBridge:
    def __init__(self, port: Optional[str] = None, baud: int = 115200, mock: bool = False):
        self.port = port
        self.baud = baud
        self.mock = mock
        self.inbox: asyncio.Queue[dict] = asyncio.Queue(maxsize=200)
        self.latest: dict[str, Any] = {}
        self.connected = asyncio.Event()
        self._ser = None
        self._write_lock = asyncio.Lock()
        self._stop = False
        self._sim = _RoomSimulator() if mock else None

    # ------------------------------------------------------------------ public
    async def run(self) -> None:
        if self.mock:
            await self._run_mock()
        else:
            await self._run_serial()

    async def send(self, obj: dict[str, Any]) -> bool:
        line = json.dumps(obj, separators=(",", ":")) + "\n"
        log.info("-> %s", line.strip())
        if self.mock:
            self._handle_frame(self._sim.handle(obj))
            return True
        if not self._ser:
            log.warning("Not connected; dropping command")
            return False
        async with self._write_lock:
            try:
                await asyncio.to_thread(self._ser.write, line.encode())
                return True
            except Exception as e:  # noqa: BLE001
                log.error("write failed: %s", e)
                self._close()
                return False

    async def set_actuators(self, **kwargs: Any) -> bool:
        cmd = sanitize_command(kwargs)
        if not cmd:
            return False
        return await self.send({"cmd": "set", **cmd})

    def stop(self) -> None:
        self._stop = True
        self._close()

    # ------------------------------------------------------------------ internals
    def _handle_frame(self, frame: Optional[dict]) -> None:
        if not frame:
            return
        if frame.get("type") == "telemetry":
            frame["rx_time"] = time.time()
            self.latest = frame
        try:
            self.inbox.put_nowait(frame)
        except asyncio.QueueFull:
            _ = self.inbox.get_nowait()
            self.inbox.put_nowait(frame)

    def _close(self) -> None:
        if self._ser:
            try:
                self._ser.close()
            except Exception:  # noqa: BLE001
                pass
        self._ser = None
        self.connected.clear()

    @staticmethod
    def autodetect_port() -> Optional[str]:
        from serial.tools import list_ports
        for p in list_ports.comports():
            desc = f"{p.description} {p.manufacturer or ''} {p.hwid}".lower()
            # ST's USB vendor id is 0x0483 (1155); Windows often just says "USB Serial Device".
            if "stlink" in desc or "st-link" in desc or "0483:374" in desc or p.vid == 0x0483:
                return p.device
        return None

    async def _run_serial(self) -> None:
        import serial  # imported lazily so --mock works without pyserial

        backoff = 1.0
        while not self._stop:
            port = self.port or self.autodetect_port()
            if not port:
                log.warning("No ST-LINK VCP found; retrying in %.0fs", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10)
                continue
            try:
                self._ser = await asyncio.to_thread(serial.Serial, port, self.baud, timeout=0.2)
                log.info("Connected to %s @ %d", port, self.baud)
                self.connected.set()
                backoff = 1.0
                await self.send({"cmd": "get"})
                await self._read_loop()
            except Exception as e:  # noqa: BLE001
                log.error("serial error on %s: %s", port, e)
            self._close()
            if not self._stop:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10)

    async def _read_loop(self) -> None:
        buf = b""
        while not self._stop and self._ser:
            chunk = await asyncio.to_thread(self._ser.read, 256)
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                text = raw.decode(errors="replace").strip()
                if not text:
                    continue
                try:
                    self._handle_frame(json.loads(text))
                except json.JSONDecodeError:
                    log.debug("non-JSON line: %r", text)
            if len(buf) > 4096:  # garbage without newlines
                buf = b""

    async def _run_mock(self) -> None:
        log.info("Running in MOCK mode (simulated STM32)")
        self.connected.set()
        self._handle_frame({"type": "boot", "fw": "jason-mock"})
        while not self._stop:
            self._handle_frame(self._sim.step())
            await asyncio.sleep(1.0)


class _RoomSimulator:
    """Simple thermal/air/light model. Fan cools and clears gas; light lowers LDR reading.

    The scenario cycles through warm, stuffy and dark conditions every few minutes so
    proactive triggers fire during a demo.
    """

    def __init__(self) -> None:
        self.t0 = time.time()
        self.temp = 26.0
        self.hum = 50.0
        self.gas = 700.0
        self.ambient_dark = 1500.0
        self.light = 0
        self.fan = 0
        self.servo = 90

    def step(self) -> dict:
        el = time.time() - self.t0
        target_temp = 27.5 + 3.0 * math.sin(el / 90.0)          # drifts 24.5..30.5
        target_gas = 900 + 900 * max(0.0, math.sin(el / 70.0))  # periodic stuffiness
        self.ambient_dark = 2200 + 1500 * math.sin(el / 120.0)  # day/night-ish
        if self.fan:
            target_temp -= 3.0
            target_gas = 500
        self.temp += (target_temp - self.temp) * 0.05 + random.uniform(-0.05, 0.05)
        self.gas += (target_gas - self.gas) * 0.08 + random.uniform(-10, 10)
        self.hum += random.uniform(-0.3, 0.3)
        ldr = self.ambient_dark - (1800 if self.light else 0) + random.uniform(-20, 20)
        return {
            "type": "telemetry",
            "t": round(self.temp, 1),
            "h": int(self.hum),
            "gas": int(max(0, min(4095, self.gas))),
            "ldr": int(max(0, min(4095, ldr))),
            "light": self.light,
            "fan": self.fan,
            "servo": self.servo,
            "dht_ok": 1,
            "ms": int(el * 1000),
        }

    def handle(self, cmd: dict) -> dict:
        c = cmd.get("cmd")
        if c == "set":
            if "light" in cmd:
                self.light = int(bool(cmd["light"]))
            if "fan" in cmd:
                self.fan = int(bool(cmd["fan"]))
            if "servo" in cmd:
                self.servo = max(0, min(180, int(cmd["servo"])))
            return {"type": "ack", "cmd": "set", "ok": 1}
        if c == "get":
            return self.step()
        if c == "ping":
            return {"type": "ack", "cmd": "ping", "ok": 1}
        return {"type": "error", "msg": "bad json"}
