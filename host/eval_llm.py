"""
eval_llm.py - See exactly what the LLM decides, with timings, without a microphone.

    python eval_llm.py                      # scripted scenarios (hot, dark+habits, stuffy, chat, replies)
    python eval_llm.py --live --port COM3   # feed real STM32 readings through every trigger
    python eval_llm.py --threads 4          # approximate the 4-thread i5-7th gen laptop

Each case prints: the input the model saw, its JSON reply, whether that reply passes the
host's checks (valid commands, speech present, expected decision), and the latency.
Results are also written to eval_results.jsonl.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time

from llm_agent import LLMAgent
from proactive_engine import SensorNormalizer, default_conditions
from serial_bridge import sanitize_command

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

BASE = {"temp_c": 24.0, "humidity_pct": 50, "air_quality": 25, "darkness": 30,
        "light": 0, "fan": 0, "servo": 0, "local_time": "Sun 14:00"}

PROPOSE_CASES = [
    dict(name="hot, no habits", trigger="hot (temp_c 29.6 >= 28.0)",
         sensors={**BASE, "temp_c": 29.6}, habits="", expect_suggest=True, expect_keys={"fan"}),
    dict(name="hot, user always accepts", trigger="hot (temp_c 28.8 >= 28.0)",
         sensors={**BASE, "temp_c": 28.8, "local_time": "Mon 15:10"},
         habits="- [accepted] hot -> fan=1: accepted (Fri 15:00 temp 29.0C)\n"
                "- [accepted] hot -> fan=1: accepted (Thu 14:40 temp 28.6C)\n"
                "Acceptance rate for this action in similar context: 100% (2 samples)",
         expect_suggest=True, expect_keys={"fan"}),
    dict(name="dark, but user declines at night", trigger="dark (darkness 80 >= 65)",
         sensors={**BASE, "darkness": 80, "local_time": "Sun 23:40"},
         habits="- [declined] dark -> light=1: declined (Sat 23:30 dark 78)\n"
                "- [declined] dark -> light=1: declined (Fri 23:55 dark 82)\n"
                "- [declined] dark -> light=1: declined (Thu 23:20 dark 79)\n"
                "Acceptance rate for this action in similar context: 0% (3 samples)",
         expect_suggest=False, expect_keys=set()),
    dict(name="dark, evening, no habits", trigger="dark (darkness 72 >= 65)",
         sensors={**BASE, "darkness": 72, "local_time": "Sun 19:05"}, habits="",
         expect_suggest=True, expect_keys={"light"}),
    dict(name="stuffy air", trigger="stuffy (air_quality 74 >= 60)",
         sensors={**BASE, "air_quality": 74}, habits="", expect_suggest=True,
         expect_keys={"fan", "servo"}),
    dict(name="stuffy, DHT11 missing", trigger="stuffy (air_quality 66 >= 60)",
         sensors={**BASE, "air_quality": 66, "temp_c": None, "humidity_pct": None,
                  "dht_warning": "temperature sensor not responding; temp/humidity unknown"},
         habits="", expect_suggest=True, expect_keys={"fan", "servo"}),
]

CONFIRM_CASES = [
    dict(name="yes w/ filler", speech="Want me to turn on the fan?", proposed={"fan": 1},
         reply="yeah sure go ahead", expect="yes"),
    dict(name="polite no", speech="Shall I switch the light on?", proposed={"light": 1},
         reply="no I'm fine for now thanks", expect="no"),
    dict(name="modify", speech="Shall I open the vent and run the fan?", proposed={"servo": 180, "fan": 1},
         reply="just open the window halfway", expect="modify", expect_cmds={"servo": 90}),
    dict(name="unrelated", speech="Want me to turn on the fan?", proposed={"fan": 1},
         reply="what time is the match tonight", expect="unclear"),
]

CHAT_CASES = [
    dict(name="device command", text="turn on the lights and the fan", expect={"light": 1, "fan": 1}),
    dict(name="room question", text="how's the air in here"),
    dict(name="unknown temperature", text="what's the temperature",
         sensors_override={"temp_c": None, "humidity_pct": None,
                           "dht_warning": "temperature sensor not responding; temp/humidity unknown"},
         forbid=r"\d+\s*(°|degrees)"),
    dict(name="web: weather", text="will it rain tomorrow in Lisbon", forbid=r"couldn'?t find"),
    dict(name="impossible request", text="make me a coffee"),
]


def verdict(ok: bool) -> str:
    return "PASS" if ok else "FAIL"


async def timed(coro):
    t = time.perf_counter()
    try:
        out = await coro
        err = None
    except Exception as e:  # noqa: BLE001
        out, err = {}, str(e)
    return out, time.perf_counter() - t, err


async def run_scripted(llm: LLMAgent, log) -> None:
    stats = []
    print("\n━━ Proactive suggestions ━━")
    for c in PROPOSE_CASES:
        out, dt, err = await timed(llm.propose(c["trigger"], c["sensors"], c["habits"],
                                               trigger_name=c["trigger"].split(" ", 1)[0]))
        cmds = sanitize_command(out.get("commands", {}))
        ok = (not err and bool(out.get("suggest")) == c["expect_suggest"]
              and (not c["expect_suggest"] or bool(cmds and set(cmds) & c["expect_keys"])))
        stats.append((ok, dt))
        print(f"\n[{verdict(ok)}] {c['name']}  ({dt:.1f}s)")
        print(f"   trigger : {c['trigger']}")
        print(f"   says    : {out.get('speech') or '(stays silent)'}")
        print(f"   commands: {cmds}   reason: {out.get('reason', '')}")
        if out.get("guardrail"):
            print(f"   guardrail: {out['guardrail']}")
        if err:
            print(f"   ERROR   : {err}")
        log({"kind": "propose", **c, "out": out, "latency": dt, "pass": ok})

    print("\n━━ Confirmation replies ━━")
    for c in CONFIRM_CASES:
        out, dt, err = await timed(llm.classify_reply(c["speech"], c["proposed"], c["reply"]))
        ok = (out.get("decision") == c["expect"]
              and sanitize_command(out.get("commands", {})) == c.get("expect_cmds", {}))
        stats.append((ok, dt))
        print(f"[{verdict(ok)}] {c['name']:<16} \"{c['reply']}\" -> {out.get('decision')} "
              f"{sanitize_command(out.get('commands', {})) or ''}  ({dt:.1f}s)")
        log({"kind": "confirm", **c, "out": out, "latency": dt, "pass": ok})

    print("\n━━ Talking to Jason ━━")
    for c in CHAT_CASES:
        sensors = {**BASE, "darkness": 70, "air_quality": 35, **c.get("sensors_override", {})}
        out, dt, err = await timed(llm.chat(c["text"], sensors, ""))
        cmds = sanitize_command(out.get("commands", {}))
        ok = (not err and bool(out.get("speech")) and cmds == c.get("expect", {})
              and not (c.get("forbid") and re.search(c["forbid"], out.get("speech", ""), re.I)))
        stats.append((ok, dt))
        print(f"\n[{verdict(ok)}] {c['name']}  ({dt:.1f}s)")
        print(f"   you     : {c['text']}")
        print(f"   jason   : {out.get('speech')}")
        print(f"   commands: {cmds}   via {out.get('source', '?')}")
        if err:
            print(f"   ERROR   : {err}")
        log({"kind": "chat", **c, "out": out, "latency": dt, "pass": ok})

    n = len(stats)
    passed = sum(bool(ok) for ok, _ in stats)
    lat = sorted(dt for _, dt in stats)
    print(f"\n━━ {passed}/{n} passed · median {lat[n // 2]:.1f}s · worst {lat[-1]:.1f}s ━━")


async def run_live(llm: LLMAgent, port: str, log) -> None:
    import serial
    norm = SensorNormalizer()
    with serial.Serial(port, 115200, timeout=1) as s:
        s.reset_input_buffer()
        frame = None
        for _ in range(20):
            line = s.readline().decode(errors="replace").strip()
            if '"telemetry"' in line:
                frame = json.loads(line)
                break
    if not frame:
        print("No telemetry from", port)
        return
    sensors = norm.normalize(frame)
    print("\nRaw from STM32 :", frame)
    print("What LLM sees  :", sensors)
    print("\nEach trigger is forced so you can see the decision on these real readings:")
    for cond in default_conditions():
        v = sensors.get(cond.metric)
        if v is None:
            print(f"\n• {cond.name:<20} skipped ({cond.metric} unknown)")
            continue
        trigger = f"{cond.name} ({cond.metric} {v}, threshold {cond.enter}) [forced for evaluation]"
        out, dt, err = await timed(llm.propose(trigger, sensors, "", trigger_name=cond.name))
        print(f"\n• {cond.name:<20} ({dt:.1f}s) suggest={out.get('suggest')} "
              f"commands={sanitize_command(out.get('commands', {}))}")
        print(f"  says  : {out.get('speech') or '(silent)'}")
        print(f"  reason: {out.get('reason', err or '')}")
        log({"kind": "live", "condition": cond.name, "sensors": sensors, "out": out, "latency": dt})
    out, dt, _ = await timed(llm.chat("how is the room right now?", sensors, ""))
    print(f"\n• chat 'how is the room right now?' ({dt:.1f}s): {out.get('speech')}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen3.5:2b")
    ap.add_argument("--base-url", default="http://localhost:11434")
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--port", default="COM3")
    ap.add_argument("--no-search", action="store_true")
    args = ap.parse_args()

    llm = LLMAgent(base_url=args.base_url, model=args.model, num_thread=args.threads,
                   enable_search=not args.no_search)
    print(f"Model {args.model} · threads {args.threads or 'all'} · loading...")
    _, dt, _ = await timed(llm.warmup())
    print(f"Loaded in {dt:.1f}s")
    with open("eval_results.jsonl", "a", encoding="utf-8") as f:
        def log(rec):
            f.write(json.dumps({"model": args.model, "threads": args.threads, **rec}, default=str) + "\n")
        if args.live:
            await run_live(llm, args.port, log)
        else:
            await run_scripted(llm, log)
    await llm.close()


if __name__ == "__main__":
    asyncio.run(main())
