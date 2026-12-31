"""
guardrails.py - Deterministic checks around a small (2B) LLM.

A 2B model writes good sentences but makes structural mistakes: it picks the wrong actuator for a
trigger, flips one value in a multi-device command, or guesses a sensor value it doesn't have.
These rules catch those cases in plain code:

* parse_device_command  "turn on the lights and the fan" -> {"light":1,"fan":1}, no LLM needed
* parse_adjustment      "just open the window halfway"   -> {"servo":90}
* filter_for_trigger    "dark" may only touch the light; "hot" only fan/vent
* drop_noops            never send a command that matches the current state
* scrub_unknown_values  remove made-up temperatures when the DHT11 is missing
"""
from __future__ import annotations

import re
from typing import Optional

# Which actuators each proactive trigger is allowed to change.
TRIGGER_KEYS: dict[str, set[str]] = {
    "hot": {"fan", "servo"},
    "cold": {"fan", "servo"},
    "stuffy": {"fan", "servo"},
    "dark": {"light"},
    "bright_light_waste": {"light"},
}

DEVICE_WORDS = {
    "light": r"lights?|lamp|lamps|bulb",
    "fan": r"fans?",
    "servo": r"window|windows|vent|vents|blinds?|shutters?|servo",
}

_QUESTION = re.compile(r"^\s*(what|what's|whats|how|is|are|why|when|where|which|who|should|do|does|did|can you tell)\b", re.I)


def _servo_amount(text: str) -> Optional[int]:
    t = text.lower()
    m = re.search(r"(\d{1,3})\s*(?:°|degrees?|deg)\b", t)
    if m:
        return max(0, min(180, int(m.group(1))))
    m = re.search(r"(\d{1,3})\s*(?:%|percent)", t)
    if m:
        return round(max(0, min(100, int(m.group(1)))) * 1.8)
    if re.search(r"\bhalf(?:way)?\b|\ba bit\b|\bslightly\b|\ba little\b", t):
        return 90 if "half" in t else 45
    if re.search(r"\b(fully|all the way|wide|completely)\b", t) and re.search(r"\bopen", t):
        return 180
    if re.search(r"\b(close|shut)\b", t):
        return 0
    if re.search(r"\bopen", t):
        return 180
    return None


def _on_off(clause: str) -> Optional[int]:
    c = clause.lower()
    if re.search(r"\b(off|stop|kill|disable|shut)\b|\bswitch(?:ed)? off\b|\bturn(?:ed)? off\b", c):
        return 0
    if re.search(r"\b(on|start|enable|run)\b", c):
        return 1
    return None


def parse_device_command(text: str) -> Optional[dict]:
    """Return commands for a plain device instruction, or None if it's not one (or ambiguous)."""
    if _QUESTION.search(text) or "?" in text:
        return None
    clauses = re.split(r"\band\b|,|\bthen\b", text, flags=re.I)
    cmds: dict[str, int] = {}
    last_onoff: Optional[int] = None
    for clause in clauses:
        found = [k for k, pat in DEVICE_WORDS.items() if re.search(rf"\b(?:{pat})\b", clause, re.I)]
        onoff = _on_off(clause)
        if onoff is not None:
            last_onoff = onoff
        for key in found:
            if key == "servo":
                amt = _servo_amount(clause)
                if amt is None:
                    return None
                cmds[key] = amt
            else:
                val = onoff if onoff is not None else last_onoff
                if val is None:
                    return None
                cmds[key] = val
    # second pass: "turn on the lights and the fan" -> action stated only in the first clause
    return cmds or None


def parse_adjustment(text: str) -> dict:
    """Commands explicitly named in a 'modify' reply (only devices the user actually mentioned)."""
    return parse_device_command(text) or {}


# Values that make sense for a trigger (a "dark" room never gets the light switched off).
TRIGGER_VALUES: dict[str, dict[str, set[int]]] = {
    "dark": {"light": {1}},
    "bright_light_waste": {"light": {0}},
    "hot": {"fan": {1}},
    "cold": {"fan": {0}},
    "stuffy": {"fan": {1}},
}


def filter_for_trigger(cmds: dict, trigger: str) -> dict:
    allowed = TRIGGER_KEYS.get(trigger)
    if allowed is None:
        return cmds
    values = TRIGGER_VALUES.get(trigger, {})
    out = {}
    for k, v in cmds.items():
        if k not in allowed or (k in values and v not in values[k]):
            continue
        if k == "servo" and trigger in ("hot", "stuffy") and v < 45:
            continue   # closing the vent never helps heat or stale air
        if k == "servo" and trigger == "cold" and v > 45:
            continue
        out[k] = v
    return out


def drop_noops(cmds: dict, sensors: dict) -> dict:
    return {k: v for k, v in cmds.items() if sensors.get(k) != v}


_DEGREES = re.compile(r"[^.!?]*\b\d{1,2}(?:\.\d)?\s*(?:°\s*C?|degrees?|celsius)[^.!?]*[.!?]?", re.I)
_PERCENT_HUM = re.compile(r"[^.!?]*\bhumidity\b[^.!?]*\d+\s*%[^.!?]*[.!?]?", re.I)


def scrub_unknown_values(speech: str, sensors: dict) -> str:
    """Drop sentences quoting a temperature/humidity the board doesn't have."""
    if sensors.get("temp_c") is None and _DEGREES.search(speech or ""):
        speech = _DEGREES.sub("", speech).strip()
        speech = (speech + " " if speech else "") + "The temperature sensor isn't responding, so I can't tell the temperature."
    if sensors.get("humidity_pct") is None and _PERCENT_HUM.search(speech or ""):
        speech = _PERCENT_HUM.sub("", speech).strip() or "The humidity sensor isn't responding."
    return speech.strip()


def describe(cmds: dict) -> str:
    """Spoken confirmation for deterministic commands."""
    parts = []
    for k, v in cmds.items():
        if k == "light":
            parts.append("light on" if v else "light off")
        elif k == "fan":
            parts.append("fan on" if v else "fan off")
        elif k == "servo":
            parts.append("vent closed" if v == 0 else "vent fully open" if v >= 170 else f"vent at {v} degrees")
    if not parts:
        return "Done."
    s = ", ".join(parts)
    return s[0].upper() + s[1:] + "."
