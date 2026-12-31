"""
proactive_engine.py - Turns raw telemetry into proactive suggestions.

Components
----------
SensorNormalizer   raw ADC -> human scales (air_quality 0..100, darkness 0..100), EMA smoothing
HysteresisMonitor  per-condition enter/exit thresholds + minimum dwell time, so noise near a
                   threshold never flaps.
CooldownManager    per-condition cooldown that grows after declines (back-off) and resets after
                   accepts.
ConfirmationFSM    IDLE -> PROPOSING -> AWAITING_CONFIRMATION -> EXECUTING -> IDLE
                   with a timeout (silence counts as "ignored").
"""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional


# --------------------------------------------------------------------------- normalization
@dataclass
class NormalizerConfig:
    gas_clean: int = 400       # ADC counts in fresh air (calibrate!)
    gas_bad: int = 2500        # ADC counts considered very poor
    ldr_bright: int = 300      # ADC counts in a bright room
    ldr_dark: int = 3500       # ADC counts in darkness
    ldr_inverted: bool = False # set True if your LDR module reads LOWER when darker
    alpha: float = 0.3         # EMA factor


class SensorNormalizer:
    def __init__(self, cfg: NormalizerConfig | None = None) -> None:
        self.cfg = cfg or NormalizerConfig()
        self._ema: dict[str, float] = {}

    def _smooth(self, key: str, value: float) -> float:
        prev = self._ema.get(key, value)
        self._ema[key] = prev + self.cfg.alpha * (value - prev)
        return self._ema[key]

    def _last(self, key: str, cast=lambda v: round(v, 1)):
        return cast(self._ema[key]) if key in self._ema else None

    @staticmethod
    def _scale(v: float, lo: float, hi: float) -> float:
        return max(0.0, min(100.0, (v - lo) * 100.0 / (hi - lo)))

    def normalize(self, t: dict[str, Any]) -> dict[str, Any]:
        c = self.cfg
        ldr = t.get("ldr", 0)
        if c.ldr_inverted:
            ldr = 4095 - ldr
        dht_ok = bool(t.get("dht_ok", 1))
        out = {
            # None when the DHT11 has never answered: the LLM is told it's unknown
            # instead of seeing 0 C / 0 % and suggesting heating.
            "temp_c": round(self._smooth("t", float(t.get("t", 0))), 1) if dht_ok else self._last("t"),
            "humidity_pct": int(self._smooth("h", float(t.get("h", 0)))) if dht_ok else self._last("h", int),
            "air_quality": int(self._smooth("gas", self._scale(t.get("gas", 0), c.gas_clean, c.gas_bad))),
            "darkness": int(self._smooth("ldr", self._scale(ldr, c.ldr_bright, c.ldr_dark))),
            "light": int(t.get("light", 0)),
            "fan": int(t.get("fan", 0)),
            "servo": int(t.get("servo", 0)),
            "local_time": datetime.now().strftime("%a %H:%M"),
        }
        if not dht_ok:
            out["dht_warning"] = ("temperature sensor not responding; temp/humidity unknown"
                                  if out["temp_c"] is None else
                                  "temperature sensor read failed; showing last good value")
        return out


# --------------------------------------------------------------------------- hysteresis
@dataclass
class Condition:
    name: str
    metric: str
    enter: float
    exit: float
    above: bool = True                 # True: trigger when metric >= enter
    dwell_s: float = 10.0              # must persist this long before firing
    relevant: Callable[[dict], bool] = lambda s: True   # e.g. skip "hot" if fan already on
    active: bool = False
    _pending_since: Optional[float] = None

    def update(self, s: dict, now: float) -> bool:
        """Returns True exactly once when the condition becomes active."""
        v = s.get(self.metric)
        if v is None:                 # sensor missing: never fire, and don't hold a pending dwell
            self._pending_since = None
            return False
        crossed_in = v >= self.enter if self.above else v <= self.enter
        crossed_out = v <= self.exit if self.above else v >= self.exit
        if self.active:
            if crossed_out:
                self.active = False
            return False
        if crossed_in and self.relevant(s):
            self._pending_since = self._pending_since or now
            if now - self._pending_since >= self.dwell_s:
                self.active = True
                self._pending_since = None
                return True
        else:
            self._pending_since = None
        return False

    def describe(self, s: dict) -> str:
        op = ">=" if self.above else "<="
        return f"{self.name} ({self.metric} {s[self.metric]} {op} {self.enter})"


def default_conditions() -> list[Condition]:
    return [
        Condition("hot", "temp_c", 28.0, 26.5, relevant=lambda s: not s["fan"]),
        Condition("cold", "temp_c", 18.0, 19.5, above=False, relevant=lambda s: s["fan"] or s["servo"] > 30),
        Condition("stuffy", "air_quality", 60, 45, relevant=lambda s: not (s["fan"] and s["servo"] > 120)),
        Condition("dark", "darkness", 65, 50, relevant=lambda s: not s["light"]),
        Condition("bright_light_waste", "darkness", 15, 25, above=False, dwell_s=60, relevant=lambda s: s["light"]),
    ]


class HysteresisMonitor:
    def __init__(self, conditions: list[Condition] | None = None) -> None:
        self.conditions = conditions or default_conditions()

    def update(self, s: dict, now: Optional[float] = None) -> list[Condition]:
        now = now or time.time()
        return [c for c in self.conditions if c.update(s, now)]

    def rearm(self, name: str) -> None:
        """Allow a condition to fire again later without leaving its band (after a decline)."""
        for c in self.conditions:
            if c.name == name:
                c.active = False


# --------------------------------------------------------------------------- cooldown
class CooldownManager:
    def __init__(self, base_s: float = 300, max_s: float = 3600, global_s: float = 45) -> None:
        self.base, self.max, self.global_gap = base_s, max_s, global_s
        self._until: dict[str, float] = {}
        self._streak: dict[str, int] = {}
        self._last_any = 0.0

    def ready(self, name: str, now: Optional[float] = None) -> bool:
        now = now or time.time()
        return now >= self._until.get(name, 0) and now - self._last_any >= self.global_gap

    def record(self, name: str, decision: str, now: Optional[float] = None) -> None:
        now = now or time.time()
        self._last_any = now
        if decision in ("accepted", "modified"):
            self._streak[name] = 0
            self._until[name] = now + self.base
        else:   # declined / ignored -> exponential back-off
            self._streak[name] = self._streak.get(name, 0) + 1
            self._until[name] = now + min(self.max, self.base * 2 ** self._streak[name])


# --------------------------------------------------------------------------- confirmation FSM
class State(enum.Enum):
    IDLE = "idle"
    PROPOSING = "proposing"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    EXECUTING = "executing"


@dataclass
class PendingSuggestion:
    trigger: str
    condition: str
    speech: str
    commands: dict
    sensors: dict
    reason: str = ""
    asked_at: float = field(default_factory=time.time)
    retries: int = 0


class ConfirmationFSM:
    def __init__(self, timeout_s: float = 20.0) -> None:
        self.state = State.IDLE
        self.pending: Optional[PendingSuggestion] = None
        self.timeout_s = timeout_s

    def begin_proposal(self) -> bool:
        if self.state != State.IDLE:
            return False
        self.state = State.PROPOSING
        return True

    def await_confirmation(self, p: PendingSuggestion) -> None:
        self.pending = p
        p.asked_at = time.time()
        self.state = State.AWAITING_CONFIRMATION

    def executing(self) -> None:
        self.state = State.EXECUTING

    def reset(self) -> None:
        self.state = State.IDLE
        self.pending = None

    def timed_out(self) -> bool:
        return (self.state == State.AWAITING_CONFIRMATION and self.pending is not None
                and time.time() - self.pending.asked_at > self.timeout_s)


class ProactiveEngine:
    """Facade combining the pieces; main.py drives it."""

    def __init__(self, normalizer: SensorNormalizer | None = None,
                 monitor: HysteresisMonitor | None = None,
                 cooldown: CooldownManager | None = None,
                 fsm: ConfirmationFSM | None = None) -> None:
        self.normalizer = normalizer or SensorNormalizer()
        self.monitor = monitor or HysteresisMonitor()
        self.cooldown = cooldown or CooldownManager()
        self.fsm = fsm or ConfirmationFSM()
        self.sensors: dict[str, Any] = {}

    def ingest(self, telemetry: dict) -> list[Condition]:
        """Normalize telemetry; return conditions that should be proposed now."""
        self.sensors = self.normalizer.normalize(telemetry)
        fired = self.monitor.update(self.sensors)
        idle = self.fsm.state == State.IDLE
        ready = [c for c in fired if idle and self.cooldown.ready(c.name)][:1]  # one at a time
        for c in fired:
            if c not in ready:
                self.monitor.rearm(c.name)   # not consumed: may fire again after dwell
        return ready
