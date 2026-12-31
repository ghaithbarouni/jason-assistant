"""
smart_bulb.py - Control a Philips WiZ smart bulb over the local network (no cloud, no extra packages).

WiZ bulbs listen for JSON on UDP port 38899 on your Wi-Fi:
    {"method":"setPilot","params":{"state":true,"dimming":100}}   -> on, full brightness
    {"method":"setPilot","params":{"state":false}}                 -> off
    {"method":"getPilot","params":{}}                              -> current state (also used to discover)

One-time setup in the WiZ app: Settings -> Security -> "Allow local communication" ON.
This works alongside the WiZ app and Alexa; nothing is unlinked.

    python smart_bulb.py discover        # find bulbs on the network
    python smart_bulb.py auto on          # the remembered bulb (by MAC), wherever it is now
    python smart_bulb.py auto off
    python smart_bulb.py 192.168.1.42 on
    python smart_bulb.py 192.168.1.42 50  # brightness 50 %
"""
from __future__ import annotations

import asyncio
import json
import re
import logging
import socket
import sys
from pathlib import Path
from typing import Optional

log = logging.getLogger("bulb")
PORT = 38899


def _remembered_mac() -> Optional[str]:
    try:
        return _norm_mac(json.loads(MEMORY.read_text()).get("mac"))
    except (OSError, ValueError):
        return None


def _remember(mac: Optional[str]) -> None:
    if mac and mac != _remembered_mac():
        try:
            MEMORY.parent.mkdir(parents=True, exist_ok=True)
            MEMORY.write_text(json.dumps({"mac": mac}))
        except OSError:
            pass


def _local_broadcasts() -> list[str]:
    """Subnet broadcast address(es) of this PC, plus the global one (some routers drop 255.255.255.255)."""
    addrs = {"255.255.255.255"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                addrs.add(".".join(ip.split(".")[:3] + ["255"]))
    except OSError:
        pass
    return sorted(addrs)


def discover(timeout: float = 2.0) -> list[dict]:
    """Broadcast getPilot and collect every WiZ bulb that answers: [{'ip':..., 'mac':..., 'state':...}]."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(timeout)
    msg = json.dumps({"method": "getPilot", "params": {}}).encode()
    for addr in _local_broadcasts():
        try:
            s.sendto(msg, (addr, PORT))
        except OSError:
            pass
    found: dict[str, dict] = {}
    try:
        while True:
            data, (ip, _) = s.recvfrom(2048)
            try:
                res = json.loads(data).get("result", {})
            except ValueError:
                continue
            found[ip] = {"ip": ip, "mac": res.get("mac"), "state": res.get("state")}
    except socket.timeout:
        pass
    finally:
        s.close()
    return list(found.values())


def _request(ip: str, method: str, params: dict, timeout: float = 1.0, retries: int = 3) -> Optional[dict]:
    """UDP can drop packets, so retry a few times until the bulb confirms."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        for _ in range(retries):
            s.sendto(json.dumps({"method": method, "params": params}).encode(), (ip, PORT))
            try:
                data, _ = s.recvfrom(2048)
                return json.loads(data)
            except (socket.timeout, ValueError):
                continue
    finally:
        s.close()
    return None


MEMORY = Path(__file__).with_name("jason_data") / "bulb.json"


def _norm_mac(mac: Optional[str]) -> Optional[str]:
    return mac.lower().replace(":", "").replace("-", "") if mac else None


class WizBulb:
    """The bulb Jason controls together with the board's light pin.

    The bulb is remembered by its MAC address, which never changes, not by its IP, which the
    router hands out and can change (e.g. on a different network with the same Wi-Fi name). If a
    command gets no reply, Jason broadcasts again, finds the same MAC at its new IP, and retries.
    """

    def __init__(self, ip: Optional[str], mac: Optional[str] = None) -> None:
        self.ip = ip
        self.mac = _norm_mac(mac)
        # The look "light on" restores. Scenes (party, ocean...) animate, so they are never restored:
        # otherwise the bulb's own memory brings the disco back on every "light on".
        self.look: dict = {"temp": 2700}

    @classmethod
    def from_arg(cls, arg: Optional[str]) -> Optional["WizBulb"]:
        """--bulb auto | --bulb <MAC> | --bulb <IP> | None.

        auto: the remembered bulb's MAC if one was saved, else the first bulb that answers."""
        if not arg:
            return None
        if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", arg):
            return cls(arg)
        wanted = _norm_mac(arg) if arg != "auto" else _remembered_mac()
        b = cls(None, wanted)
        if not b.locate():
            log.warning("💡 no WiZ bulb answered yet; will keep looking when the light is used "
                        "(same Wi-Fi? 'Allow local communication' on in the WiZ app?)")
        return b

    def locate(self) -> bool:
        """Broadcast and (re)find this bulb's current IP."""
        bulbs = discover()
        pick = next((x for x in bulbs if self.mac and _norm_mac(x["mac"]) == self.mac), None)
        if pick is None and bulbs and not self.mac:
            pick = bulbs[0]
        if pick is None:
            if self.mac and bulbs:
                log.warning("💡 found WiZ bulb(s) %s but not the saved one (%s); use --bulb <mac>",
                            ", ".join(f"{x['ip']} ({x['mac']})" for x in bulbs), self.mac)
            return False
        if pick["ip"] != self.ip:
            log.info("💡 WiZ bulb %s at %s", pick["mac"], pick["ip"])
        self.ip, self.mac = pick["ip"], _norm_mac(pick["mac"])
        _remember(self.mac)
        return True

    def set(self, on: bool, brightness: int = 100) -> bool:
        params = ({"state": True, **self.look, "dimming": max(10, min(100, brightness))} if on
                  else {"state": False})
        r = _request(self.ip, "setPilot", params) if self.ip else None
        if not (r and r.get("result", {}).get("success")) and self.locate():   # IP may have changed
            r = _request(self.ip, "setPilot", params)
        ok = bool(r and r.get("result", {}).get("success"))
        if not ok:
            log.warning("💡 bulb did not confirm %s", "on" if on else "off")
        return ok

    def is_on(self) -> Optional[bool]:
        if not self.ip and not self.locate():
            return None
        r = _request(self.ip, "getPilot", {})
        return None if not r else bool(r.get("result", {}).get("state"))

    async def aset(self, on: bool, brightness: int = 100) -> bool:
        return await asyncio.to_thread(self.set, on, brightness)

    def style(self, params: dict) -> bool:
        """Colour / white temperature / scene / brightness, e.g. {"r":255,"g":0,"b":0} (turns it on)."""
        if {"r", "g", "b"} & params.keys():
            self.look = {k: params[k] for k in ("r", "g", "b")}
        elif "temp" in params:
            self.look = {"temp": params["temp"]}
        params = {"state": True, **params}
        r = _request(self.ip, "setPilot", params) if self.ip else None
        if not (r and r.get("result", {}).get("success")) and self.locate():
            r = _request(self.ip, "setPilot", params)
        ok = bool(r and r.get("result", {}).get("success"))
        if not ok:
            log.warning("💡 bulb did not confirm %s", params)
        return ok

    async def astyle(self, params: dict) -> bool:
        return await asyncio.to_thread(self.style, params)


# --------------------------------------------------------------------------- spoken light styles
COLOURS = {
    "red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 0, 255), "yellow": (255, 200, 0),
    "orange": (255, 100, 0), "purple": (140, 0, 255), "violet": (140, 0, 255), "pink": (255, 40, 150),
    "magenta": (255, 0, 255), "cyan": (0, 255, 255), "turquoise": (0, 220, 180), "teal": (0, 160, 140),
    "lime": (150, 255, 0), "gold": (255, 170, 0), "indigo": (75, 0, 255),
}
WHITES = {"warm white": 2700, "warm": 2700, "cozy": 2200, "candle": 2200, "neutral white": 4000,
          "white": 4000, "daylight": 5500, "cool white": 6500, "cool": 6500, "cold white": 6500}
SCENES = {"ocean": 1, "romance": 2, "romantic": 2, "sunset": 3, "party": 4, "fireplace": 5,
          "relax": 16, "focus": 15, "night light": 14, "tv time": 18}
_STYLE_VERB = re.compile(r"\b(lights?|lamp|bulb|colou?r|make it|set it|turn it|change it|mode|scene|"
                         r"brightness|dim|brighter|darker)\b", re.I)


def parse_style(text: str) -> Optional[tuple[dict, str]]:
    """'make the light blue' -> ({"r":0,"g":0,"b":255}, "blue"); None if it isn't a style request."""
    t = text.lower()
    # Short commands may skip the word "light" ("Jason, warm white at 50%"), but only with an
    # unambiguous style name: a bare "it's warm" must not touch the bulb.
    named = re.search(r"\b(" + "|".join(list(COLOURS) +
                      ["warm white", "cool white", "cold white", "daylight"]) + r")\b", t)
    short = named and len(re.sub(r"\bjason\b", "", t).split()) <= 6
    if not (_STYLE_VERB.search(t) or short) or re.search(r"\boff\b", t) or "?" in t or re.match(r"\s*(what|which|is|are|how)\b", t):
        return None
    params, said = {}, []
    for name, sid in SCENES.items():
        if re.search(rf"\b{name}\b", t):
            params["sceneId"] = sid
            said.append(f"{name} mode")
            break
    if not params:
        for name in sorted(WHITES, key=len, reverse=True):     # "warm white" before "white"
            if re.search(rf"\b{name}\b", t):
                params["temp"] = WHITES[name]
                said.append(name)
                break
    if not params:
        for name, (r, g, b) in COLOURS.items():
            if re.search(rf"\b{name}\b", t):
                params.update(r=r, g=g, b=b)
                said.append(name)
                break
    m = re.search(r"\b(\d{1,3})\s*(%|percent)", t)
    if m:
        params["dimming"] = max(10, min(100, int(m.group(1))))
        said.append(f"{params['dimming']} percent")
    elif re.search(r"\b(dim|darker|lower)\b", t):
        params["dimming"] = 30
        said.append("dimmed")
    elif re.search(r"\b(brighter|full brightness|max(imum)? brightness)\b", t):
        params["dimming"] = 100
        said.append("full brightness")
    return (params, " and ".join(said)) if params else None


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] == "discover":
        bulbs = discover()
        print("\n".join(f"{b['ip']}  mac {b['mac']}  on={b['state']}" for b in bulbs) or
              "No bulbs found. In the WiZ app: Settings -> Security -> Allow local communication, "
              "and make sure this PC is on the same Wi-Fi as the bulb.")
    else:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        target, what = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "on")
        b = WizBulb.from_arg(target)
        if what.isdigit():
            print(b.set(True, int(what)))
        else:
            print(b.set(what.lower() == "on"))
