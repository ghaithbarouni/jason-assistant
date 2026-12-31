"""
rag_memory.py - Local habit memory.

Every proactive suggestion and the user's answer is stored with its sensor context:
  * SQLite (source of truth, structured stats: acceptance rate by action / hour band)
  * Vector index for similarity retrieval:
      - ChromaDB (persistent, default embedding model) if installed
      - otherwise a built-in feature-vector index (numeric sensor features + time-of-day on a
        circle), which needs no downloads and is often *better* for this numeric data.

`habits_for()` returns a compact text block that is injected into the LLM prompt.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

log = logging.getLogger("rag")

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    trigger    TEXT NOT NULL,
    action_key TEXT NOT NULL,          -- canonical e.g. "fan=1" or "fan=1,servo=180"
    commands   TEXT NOT NULL,          -- JSON
    decision   TEXT NOT NULL,          -- accepted | declined | modified | ignored
    sensors    TEXT NOT NULL,          -- JSON snapshot
    utterance  TEXT
);
CREATE INDEX IF NOT EXISTS idx_action ON decisions(action_key);
"""


def action_key(commands: dict) -> str:
    return ",".join(f"{k}={commands[k]}" for k in sorted(commands)) or "none"


def _features(sensors: dict, ts: float) -> list[float]:
    """Normalized numeric embedding: comfort variables + cyclic time of day / weekday."""
    dt = datetime.fromtimestamp(ts)
    hour = dt.hour + dt.minute / 60

    def val(key: str, neutral: float) -> float:
        v = sensors.get(key)          # None when a sensor is missing -> neutral, adds no distance
        return neutral if v is None else float(v)

    return [
        (val("temp_c", 22) - 22) / 8,
        (val("humidity_pct", 50) - 50) / 30,
        val("air_quality", 0) / 100,
        val("darkness", 0) / 100,
        math.sin(2 * math.pi * hour / 24) * 1.5,   # time of day weighted higher:
        math.cos(2 * math.pi * hour / 24) * 1.5,   # habits are strongly time-dependent
        0.5 if dt.weekday() >= 5 else 0.0,
    ]


def _describe(sensors: dict, ts: float) -> str:
    dt = datetime.fromtimestamp(ts)
    return (f"{dt:%a %H:%M} temp {sensors.get('temp_c')}C hum {sensors.get('humidity_pct')}% "
            f"air {sensors.get('air_quality')} dark {sensors.get('darkness')}")


@dataclass
class Memory:
    trigger: str
    action_key: str
    decision: str
    summary: str
    distance: float


class HabitMemory:
    def __init__(self, db_dir: str | Path = "jason_data", use_chroma: bool = True) -> None:
        self.dir = Path(db_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.dir / "habits.sqlite3", check_same_thread=False)
        self.db.executescript(SCHEMA)
        self._chroma = None
        if use_chroma:
            try:
                import chromadb
                client = chromadb.PersistentClient(path=str(self.dir / "chroma"))
                self._chroma = client.get_or_create_collection(
                    "habits", metadata={"hnsw:space": "l2"})
                log.info("RAG: ChromaDB vector store enabled")
            except Exception as e:  # noqa: BLE001
                log.info("RAG: ChromaDB unavailable (%s); using built-in feature index", e)

    # ------------------------------------------------------------------ write
    def log_decision(self, trigger: str, commands: dict, decision: str, sensors: dict,
                     utterance: Optional[str] = None, ts: Optional[float] = None) -> int:
        ts = ts or time.time()
        key = action_key(commands)
        cur = self.db.execute(
            "INSERT INTO decisions (ts, trigger, action_key, commands, decision, sensors, utterance)"
            " VALUES (?,?,?,?,?,?,?)",
            (ts, trigger, key, json.dumps(commands), decision, json.dumps(sensors), utterance),
        )
        self.db.commit()
        row_id = cur.lastrowid
        if self._chroma is not None:
            try:
                self._chroma.add(
                    ids=[str(row_id)],
                    embeddings=[_features(sensors, ts)],
                    documents=[f"{trigger} -> {key}: {decision} ({_describe(sensors, ts)})"],
                    metadatas=[{"trigger": trigger, "action_key": key, "decision": decision}],
                )
            except Exception as e:  # noqa: BLE001
                log.warning("chroma add failed: %s", e)
        log.info("🧠 logged %s for %s (%s)", decision, key, trigger)
        return row_id

    # ------------------------------------------------------------------ read
    def similar(self, trigger: str, sensors: dict, k: int = 5) -> list[Memory]:
        now = time.time()
        q = _features(sensors, now)
        if self._chroma is not None and self._chroma.count() > 0:
            try:
                res = self._chroma.query(query_embeddings=[q], n_results=min(k, self._chroma.count()),
                                         where={"trigger": trigger})
                return [
                    Memory(m["trigger"], m["action_key"], m["decision"], doc, d)
                    for m, doc, d in zip(res["metadatas"][0], res["documents"][0], res["distances"][0])
                ]
            except Exception as e:  # noqa: BLE001
                log.debug("chroma query failed, falling back: %s", e)

        rows = self.db.execute(
            "SELECT ts, trigger, action_key, decision, sensors FROM decisions WHERE trigger=? "
            "ORDER BY ts DESC LIMIT 500", (trigger,)).fetchall()
        scored = []
        for ts, trig, key, dec, sj in rows:
            s = json.loads(sj)
            d = math.dist(q, _features(s, ts))
            scored.append(Memory(trig, key, dec, f"{trig} -> {key}: {dec} ({_describe(s, ts)})", d))
        scored.sort(key=lambda m: m.distance)
        return scored[:k]

    def acceptance(self, memories: list[Memory]) -> tuple[float, int]:
        """Distance-weighted acceptance rate over retrieved neighbours."""
        num = den = 0.0
        for m in memories:
            if m.decision == "ignored":
                continue
            w = 1.0 / (1.0 + m.distance)
            den += w
            num += w * (1.0 if m.decision in ("accepted", "modified") else 0.0)
        n = sum(1 for m in memories if m.decision != "ignored")
        return (num / den if den else 0.5), n

    def habits_for(self, trigger: str, sensors: dict, k: int = 5) -> str:
        mems = self.similar(trigger, sensors, k)
        if not mems:
            return ""
        rate, n = self.acceptance(mems)
        lines = [f"- [{m.decision}] {m.summary}" for m in mems]
        lines.append(f"Acceptance rate for this action in similar context: {rate:.0%} ({n} samples)")
        return "\n".join(lines)

    def should_suppress(self, trigger: str, sensors: dict, min_samples: int = 3,
                        threshold: float = 0.2) -> bool:
        """Cheap pre-filter: skip the LLM entirely if the user reliably says no here."""
        rate, n = self.acceptance(self.similar(trigger, sensors, 6))
        return n >= min_samples and rate < threshold

    def stats(self) -> list[tuple]:
        return self.db.execute(
            "SELECT trigger, action_key, decision, COUNT(*) FROM decisions "
            "GROUP BY trigger, action_key, decision ORDER BY trigger").fetchall()
