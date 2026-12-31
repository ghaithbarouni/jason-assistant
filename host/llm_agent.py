"""
llm_agent.py - OpenAI-compatible chat client (Ollama by default) with structured JSON output
and a DuckDuckGo web-search tool.

Tool use is implemented as a JSON protocol ("action": "search") rather than native function
calling, so it works with any local model served by Ollama, LM Studio, llama.cpp or OpenAI.
At most `max_searches` round-trips are allowed per request.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Any, Optional

import httpx

import fixtures
import weather
import guardrails
import prompts
from serial_bridge import sanitize_command

log = logging.getLogger("llm")
think = logging.getLogger("think")   # Jason's reasoning trace (main.py --no-trace hides it)


_NO_RESULTS = "NO RESULTS. Tell the user you could not look this up; do not answer from memory."
_FILLER = re.compile(r"^\s*(hey |ok |so )?(can you tell me |do you know )?(what|what's|whats|who|when|where|which|"
                     r"how many|how much|how|is|are|was|were|did|does|do)\b\s*", re.I)


def _keywords(query: str) -> str:
    """'where does Lionel Messi play currently?' -> 'Lionel Messi play currently'"""
    q = _FILLER.sub("", query).strip(" ?.!")
    q = re.sub(r"(\w)['\u2019]s\b", r"\1", q)         # "Barcelona's" -> "Barcelona"
    return re.sub(r"\b(the|a|an|is|are|does|do|did|of|in|his|her|their)\b", " ", q, flags=re.I).strip() or query


def _ddgs(query: str, backend: str, n: int) -> list[str]:
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS
    hits = DDGS().text(query, max_results=n, backend=backend)
    return [f"- {h.get('title', '')}: {h.get('body', '')[:240]}" for h in hits]


def _wikipedia(query: str, n: int = 2) -> list[str]:
    """Wikipedia's own API: no key, rarely rate-limited; good for facts about people, places, dates."""
    # Wikimedia's bot policy requires contact details in the User-Agent; only used when you set
    # JASON_WIKI_CONTACT (an email or URL of your choosing), otherwise this fallback is skipped.
    contact = os.getenv("JASON_WIKI_CONTACT")
    if not contact:
        return []
    headers = {"User-Agent": f"JasonRoomAssistant/1.0 ({contact})"}
    with httpx.Client(timeout=6, headers=headers) as c:
        r = c.get("https://en.wikipedia.org/w/api.php", params={
            "action": "query", "list": "search", "srsearch": query, "srlimit": n, "format": "json"})
        titles = [h["title"] for h in r.json().get("query", {}).get("search", [])]
        out = []
        for t in titles:
            s = c.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{t.replace(' ', '_')}")
            if s.status_code == 200:
                out.append(f"- {t} (Wikipedia): {s.json().get('extract', '')[:400]}")
        return out


_TIME_SENSITIVE = re.compile(
    r"\b(next|upcoming|today|tonight|tomorrow|yesterday|this (week|weekend|month)|now|right now|"
    r"currently|current|latest|recent|last|score|result|playing|match|game|fixture|schedule|news)\b", re.I)


_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _pin_dates(text: str, iso: str) -> str:
    """Rewrite 'tomorrow' / 'on Wednesday' in an article as real dates relative to when it was
    published, then label each one as today / past / upcoming, which a 2B model can follow."""
    try:
        pub = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().date()
    except ValueError:
        return text
    today = datetime.now().date()

    def tag(d) -> str:
        rel = "TODAY" if d == today else "already happened" if d < today else "upcoming"
        return f"{d:%A %d %b} ({rel})"

    shift = {"today": 0, "tonight": 0, "tomorrow": 1, "yesterday": -1, "last night": -1}

    def repl(m):   # one pass, so a replaced word is never matched again
        w = m.group(1).lower()
        if w in shift:
            return tag(pub + timedelta(days=shift[w]))
        return tag(pub + timedelta(days=(_WEEKDAYS.index(w) - pub.weekday()) % 7))
    return re.sub(r"\b(today|tonight|tomorrow|yesterday|last night|monday|tuesday|wednesday|thursday|"
                  r"friday|saturday|sunday)\b", repl, text, flags=re.I)


def _days_old(iso: str) -> int:
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().date()
    except ValueError:
        return 999
    return (datetime.now().date() - d).days


def _age(iso: str) -> str:
    """'2026-11-29T04:35:34+00:00' -> 'today' / 'yesterday' / '3 days ago (2026-11-26)'."""
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().date()
    except ValueError:
        return iso[:10]
    days = (datetime.now().date() - d).days
    return "today" if days <= 0 else "yesterday" if days == 1 else f"{days} days ago ({d:%d %b})"


def news_hits(query: str, n: int) -> list[dict]:
    """Raw dated news articles from the last week about the query's subject, newest first."""
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS
    # News search works best on the subject alone ("FC Barcelona"); recent coverage of a team
    # or person naturally includes their next fixture or latest result.
    subject = " ".join(re.findall(r"\b[A-Z][\w.-]*", query)) or query
    hits, seen = [], set()
    for q in (subject, f"{subject} match"):   # the engine returns few results per query; merge two
        try:
            for h in DDGS().news(q, max_results=n * 3, timelimit="w"):
                if h.get("url") not in seen:
                    seen.add(h.get("url"))
                    hits.append(h)
        except Exception as e:  # noqa: BLE001
            log.debug("news search %r failed: %s", q, e)
    # The engine doesn't always honour the time limit, so drop anything older than a week.
    hits = [h for h in hits if _days_old(h.get("date", "")) <= 7]
    # Keep only articles that mention the subject (capitalised words such as "Barcelona").
    names = [w.lower() for w in re.findall(r"\b[A-Z][\w-]{2,}", query)]
    if names:
        hits = [h for h in hits if any(w in (h.get("title", "") + h.get("body", "")).lower() for w in names)]
    hits.sort(key=lambda h: h.get("date", ""), reverse=True)
    return hits[:n]


def _news(query: str, n: int) -> list[str]:
    """Dated news from the last week, newest first, so 'next game' isn't answered from old pages."""
    hits = news_hits(query, n)
    # A 2B model weighs every line equally, so today's articles go in their own labelled block.
    today = [h for h in hits if _age(h.get("date", "")) == "today"]
    older = [h for h in hits if h not in today]
    line = lambda h: _pin_dates(f"{h.get('title', '')}: {h.get('body', '')[:240]}", h.get("date", ""))
    out = []
    if today:
        out.append("PUBLISHED TODAY (most current):")
        out += [f"- {line(h)}" for h in today]
    if older:
        out.append("OLDER ARTICLES:")
        out += [f"- [{_age(h.get('date', ''))}] {line(h)}" for h in older]
    return out


def web_search(query: str, max_results: int = 4) -> str:
    """Try several engines until one answers. Free search engines rate-limit automated clients at
    random, so a single engine fails often; trying them in turn rarely comes back empty.
    Time-sensitive questions (next game, latest score, news) go to dated news first."""
    kw = _keywords(query)
    attempts = []
    if _TIME_SENSITIVE.search(query):
        attempts.append(("news", lambda: _news(kw, max_results + 1)))
    attempts += [
        ("auto", lambda: _ddgs(query, "auto", max_results)),
        ("google", lambda: _ddgs(kw, "google", max_results)),
        ("yandex", lambda: _ddgs(kw, "yandex", max_results)),
        ("bing", lambda: _ddgs(kw, "bing", max_results)),
        ("wikipedia", lambda: _wikipedia(kw)),
    ]
    for name, fn in attempts:
        try:
            hits = fn()
            if hits:
                log.debug("search hit via %s", name)
                return "\n".join(hits)
        except Exception as e:  # noqa: BLE001
            log.debug("search via %s failed: %s", name, e)
    log.warning("web search found nothing for %r (all engines)", query)
    return _NO_RESULTS


def _extract_json(text: str) -> dict[str, Any]:
    """Robustly pull the first JSON object out of a model reply."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    depth, start = 0, None
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    return json.loads(text[start : i + 1])
                except json.JSONDecodeError:
                    start = None
    raise ValueError(f"no JSON object in reply: {text[:200]!r}")


class LLMAgent:
    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        model: str = "qwen3.5:2b",
        api_key: Optional[str] = None,
        temperature: float = 0.2,
        max_searches: int = 1,
        enable_search: bool = True,
        backend: str = "ollama",
        num_ctx: int = 4096,
        num_thread: Optional[int] = None,
    ) -> None:
        self.num_thread = num_thread
        self.backend = backend
        self.num_ctx = num_ctx
        base_url = base_url.rstrip("/")
        if backend == "ollama" and base_url.endswith("/v1"):
            base_url = base_url[:-3]
        self.base_url = base_url
        self.model = model
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "ollama")
        self.temperature = temperature
        self.max_searches = max_searches
        self.enable_search = enable_search
        self.kb = None   # knowledge.KnowledgeBase, set by main when the documents are indexed
        self._client = httpx.AsyncClient(timeout=60)

    async def close(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ core
    async def _post(self, messages: list[dict], json_mode: bool = True) -> str:
        if self.backend == "ollama":
            # Native Ollama API: lets us disable Qwen3 "thinking" (much faster on a 2B model)
            # and constrain output to JSON.
            body = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                **({"format": "json"} if json_mode else {}),
                "think": False,
                "keep_alive": "30m",
                "options": {"temperature": self.temperature, "num_ctx": self.num_ctx,
                            **({"num_thread": self.num_thread} if self.num_thread else {})},
            }
            r = await self._client.post(f"{self.base_url}/api/chat", json=body)
            r.raise_for_status()
            return r.json()["message"]["content"]
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            **({"response_format": {"type": "json_object"}} if json_mode else {}),
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        r = await self._client.post(f"{self.base_url}/chat/completions", json=body, headers=headers)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]

    async def warmup(self) -> None:
        """Load the model into memory so the first real request isn't slow."""
        try:
            # First load from disk can take a minute+ on a slow laptop.
            if self.backend == "ollama":
                r = await self._client.post(f"{self.base_url}/api/generate", timeout=300,
                                            json={"model": self.model, "prompt": "", "keep_alive": "30m"})
                r.raise_for_status()
            else:
                await self._post([{"role": "user", "content": 'Reply {"ok":true}'}])
            log.info("LLM '%s' ready (%s)", self.model, self.backend)
        except Exception as e:  # noqa: BLE001
            log.warning("LLM warmup failed (%s). Is Ollama running and '%s' pulled?", e, self.model)

    async def _complete(self, messages: list[dict]) -> dict[str, Any]:
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                content = await self._post(messages)
                content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
                out = _extract_json(content)
                shown = {k: v for k, v in out.items() if v not in ("", {}, None)}
                think.info("💭 LLM → %s", json.dumps(shown, ensure_ascii=False))
                return out
            except (httpx.HTTPError, ValueError, KeyError) as e:
                last_err = e
                log.warning("LLM attempt %d failed: %s", attempt + 1, e)
                messages = messages + [{"role": "user", "content": "Reply with valid JSON only."}]
        raise RuntimeError(f"LLM unavailable: {last_err}")

    async def _run_with_tools(self, system: str, fewshot: list[dict], user: str,
                              max_searches: Optional[int] = None) -> dict[str, Any]:
        messages = [{"role": "system", "content": system}, *fewshot, {"role": "user", "content": user}]
        budget = self.max_searches if max_searches is None else max_searches
        for i in range(budget + 1):
            out = await self._complete(messages)
            if out.get("action") != "search":
                return out
            query = str(out.get("query", "")).strip()
            if not query or not self.enable_search:
                messages += [{"role": "assistant", "content": json.dumps(out)},
                             {"role": "user", "content": prompts.SEARCH_FOLLOWUP.format(results="Search disabled.")}]
                continue
            if i == budget:
                # Budget used up: don't run a search whose results would be thrown away;
                # make the model answer with what it already has.
                messages += [{"role": "assistant", "content": json.dumps(out)},
                             {"role": "user", "content": "No more searches. Give your final JSON answer now "
                                                         "with action \"respond\", using only WEB CONTEXT above."}]
                final = await self._complete(messages)
                final["action"] = "respond"
                return final
            think.info("🧭 the LLM asked for a search itself")
            log.info("🔧 tool: web_search(%r)", query)
            results = await asyncio.to_thread(web_search, query)
            messages += [{"role": "assistant", "content": json.dumps(out)},
                         {"role": "user", "content": prompts.SEARCH_FOLLOWUP.format(results=results)}]
        out["action"] = "respond"
        return out

    # ------------------------------------------------------------------ tasks
    async def propose(self, trigger: str, sensors: dict, habits: str,
                      trigger_name: Optional[str] = None) -> dict[str, Any]:
        name = trigger_name or trigger.split(" ", 1)[0]
        allowed = guardrails.TRIGGER_KEYS.get(name)
        allow_line = f"\nALLOWED ACTUATORS for this trigger: {', '.join(sorted(allowed))}" if allowed else ""
        user = (f"TRIGGER: {trigger}{allow_line}\nSENSORS: {json.dumps(sensors)}\n"
                f"USER HABITS:\n{habits or 'none yet'}\nWEB CONTEXT: none")
        out = await self._run_with_tools(prompts.PROACTIVE_SYSTEM, prompts.PROACTIVE_FEWSHOT, user)
        raw = sanitize_command(out.get("commands") or {})
        cmds = guardrails.drop_noops(guardrails.filter_for_trigger(raw, name), sensors)
        if cmds != raw:
            out["guardrail"] = f"commands {raw} -> {cmds}"
            if cmds and out.get("speech"):
                # the sentence may describe a dropped action; say what will actually happen
                out["speech"] = f"Shall I switch the {guardrails.describe(cmds)[:-1].lower()}?"
        out["commands"] = cmds
        out["speech"] = guardrails.scrub_unknown_values(out.get("speech") or "", sensors)
        out["suggest"] = bool(out.get("suggest")) and bool(out["speech"]) and bool(cmds)
        return out

    async def classify_reply(self, suggestion: str, proposed: dict, reply: str) -> dict[str, Any]:
        quick = _keyword_decision(reply)
        if quick:  # skip the LLM for obvious yes/no — lower latency
            return {"decision": quick, "commands": {},
                    "speech": "Done." if quick == "yes" else "Okay, I'll leave it."}
        user = f'SUGGESTION: "{suggestion}" PROPOSED: {json.dumps(proposed)}\nREPLY: "{reply}"'
        messages = [{"role": "system", "content": prompts.CONFIRM_SYSTEM},
                    *prompts.CONFIRM_FEWSHOT, {"role": "user", "content": user}]
        out = await self._complete(messages)
        if out.get("decision") not in ("yes", "no", "modify", "unclear"):
            out["decision"] = "unclear"
        # Only trust device changes the user actually spoke about.
        explicit = guardrails.parse_adjustment(reply)
        if explicit and out["decision"] in ("modify", "unclear", "no"):
            out.update(decision="modify", commands=explicit, speech=guardrails.describe(explicit))
        elif out["decision"] == "modify":
            out.update(decision="unclear", commands={})   # model invented a change
        else:
            out["commands"] = {}
        return out

    async def answer_from_docs(self, text: str) -> Optional[dict[str, Any]]:
        """Retrieve -> augment -> generate. None when the documents don't cover the question."""
        log.info("🔧 tool: rag_search(%r)", text)
        chunks = await asyncio.to_thread(self.kb.relevant, text)
        if not chunks:
            think.info("📚 RAG: no document covers this")
            return None
        think.info("🧭 route: documents cover it → RAG answer")
        log.info("📚 RAG: %s", ", ".join(f"{c.source} > {c.title} ({c.score:.2f})" for c in chunks))
        context = "\n\n".join(f"<doc source=\"{c.source}\" section=\"{c.title}\">\n{c.text}\n</doc>"
                              for c in chunks)
        messages = [{"role": "system", "content": prompts.RAG_SYSTEM},
                    *prompts.RAG_FEWSHOT,
                    {"role": "user", "content": f"CONTEXT:\n{context}\n\nQUESTION: {text}"}]
        speech = (await self._post(messages, json_mode=False)).strip().strip('"')
        think.info("💭 LLM (RAG) → %s", speech)
        speech = re.sub(r"(?s)<think>.*?</think>", "", speech).strip()
        # Spoken answers stay short: keep the first two sentences.
        speech = " ".join(re.split(r"(?<=[.!?])\s+", speech)[:2])
        if not speech or "NOT_IN_DOCS" in speech:
            log.info("📚 RAG: documents don't answer it; trying the web")
            return None
        if not grounded(speech, context, text):
            log.info("🛡  ungrounded RAG answer dropped: %s", speech)
            return None
        return {"action": "respond", "commands": {}, "speech": speech, "source": "rag",
                "sources": [f"{c.source} > {c.title}" for c in chunks]}

    async def chat(self, text: str, sensors: dict, habits: str) -> dict[str, Any]:
        direct = guardrails.parse_device_command(text)
        if direct:   # plain device instruction: exact, instant, no LLM
            think.info("🧭 route: device command → rules (no LLM) %s", direct)
            cmds = guardrails.drop_noops(direct, sensors)
            return {"action": "respond", "commands": cmds, "source": "rules",
                    "speech": guardrails.describe(cmds) if cmds else "That's already how it is."}
        # Small models (2B) often forget to request a search, so route obvious
        # "outside world" questions to the search tool up front.
        # Next game / last result: picked from dated news by rules (fixtures.py); the 2B model
        # can't reliably tell which of two dated events comes first.
        if self.enable_search and (fixtures.NEXT_Q.search(text) or fixtures.LAST_Q.search(text)):
            think.info("🧭 route: sports fixture question → dated news + rules (no LLM)")
            log.info("🔧 tool: news_search(%r)", _keywords(text))
            try:
                hits = await asyncio.to_thread(news_hits, _keywords(text), 12)
                speech = fixtures.answer(text, hits)
            except Exception as e:  # noqa: BLE001
                log.debug("fixture lookup failed: %s", e)
                speech = None
            if not speech:   # the model would only invent a date, so admit it instead
                subject = fixtures.subject_of(_keywords(text))[0] or "that team"
                kind = "next game" if fixtures.NEXT_Q.search(text) else "last result"
                speech = f"I couldn't find a confirmed {kind} for {subject} in today's news, so I'd rather not guess."
            return {"action": "respond", "commands": {}, "speech": speech, "source": "fixtures"}
        # Weather: numbers from the Open-Meteo API, phrased by code (no LLM, nothing to invent).
        if self.enable_search and weather.WEATHER_Q.search(text):
            think.info("🧭 route: weather question → Open-Meteo API (no LLM)")
            log.info("🔧 tool: weather_api(%r)", weather._city(text))
            try:
                speech = await asyncio.to_thread(weather.answer, text)
            except Exception as e:  # noqa: BLE001
                log.debug("weather API failed: %s", e)
                speech = None
            if speech:
                return {"action": "respond", "commands": {}, "speech": speech, "source": "weather"}
        # Document RAG: questions about topics in docs/knowledge (Tunisia, Algeria...) are answered
        # from those documents first; the web is only the fallback.
        if self.kb is not None:
            rag = await self.answer_from_docs(text)
            if rag:
                return rag
        web = "none"
        if self.enable_search and _needs_web(text):
            think.info("🧭 route: outside-world question → web search, then LLM answers from results")
            log.info("🔧 tool: web_search(%r)", text)
            web = await asyncio.to_thread(web_search, text)
            if web == _NO_RESULTS:
                return {"action": "respond", "commands": {}, "source": "llm+search",
                        "speech": "I couldn't look that up right now, so I don't know."}
        if web == "none":
            think.info("🧭 route: room / chat question → LLM with live sensor data")
        user = (f"SENSORS: {json.dumps(sensors)}\nUSER HABITS:\n{habits or 'none'}\n"
                f"WEB CONTEXT: {web}\nUSER: \"{text}\"")
        now = datetime.now()
        user = f"TODAY IS {now:%A %d %B %Y}, time {now:%H:%M}.\n" + user
        if web != "none":
            user += ("\nThe user is asking about the outside world: answer from WEB CONTEXT only, "
                     "do not mention room sensors. Results marked 'published today' are the most "
                     "current; events dated before today are over, so never give one as 'next'. "
                     "If the results don't clearly answer, say you're not sure instead of guessing.")
        # Already searched: one more search costs ~7 s and rarely adds anything on a 2B model.
        out = await self._run_with_tools(prompts.CHAT_SYSTEM, prompts.CHAT_FEWSHOT, user,
                                         max_searches=0 if web != "none" else None)
        cmds = sanitize_command(out.get("commands") or {})
        # The model may only change devices the user named; questions never move hardware.
        named = {k for k, pat in guardrails.DEVICE_WORDS.items() if re.search(rf"\b(?:{pat})\b", text, re.I)}
        out["commands"] = guardrails.drop_noops({k: v for k, v in cmds.items() if k in named}, sensors)
        if web == "none":   # with web results, a temperature is about outside, not a guess
            out["speech"] = guardrails.scrub_unknown_values(out.get("speech") or "", sensors)
        elif not (out.get("speech") or "").strip():   # the model gave up on the results
            out["speech"] = "The search didn't give me a clear answer, so I don't want to guess."
        elif not grounded(out.get("speech") or "", web, text):
            log.info("🛡  ungrounded answer dropped: %s", out.get("speech"))
            out["speech"] = "I couldn't find reliable information on that, so I don't want to guess."
        out["source"] = "llm+search" if web != "none" else "llm"
        return out


_NEEDS_WEB = re.compile(
    r"\b(weather|forecast|rain|snow|outside|outdoor|news|latest|today'?s|tomorrow|score|price|"
    r"who is|who was|what is the capital|search|look up|google)\b", re.IGNORECASE)

# A 2B model invents facts (e.g. "a thousand Ballon d'Ors"), so every factual question that isn't
# about this room, simple maths or Jason itself gets a web search first.
_FACT_QUESTION = re.compile(
    r"^\s*(who|what|what's|whats|when|where|which|why|how (many|much|old|long|far|tall|big)|"
    r"is|are|was|were|did|does|do|has|have|can you tell)\b", re.I)
_LOCAL = re.compile(
    r"\b(room|in here|inside|temp\w*|humid\w*|air|gas|stuffy|dark|bright|light|lamp|fan|vent|window|"
    r"blinds?|sensor\w*|you|your|yourself|jason|time is it|date)\b", re.I)
_MATH = re.compile(r"^[\s\w']*?\d+(\.\d+)?\s*(\+|-|plus|minus|times|x|\*|divided by|/)\s*\d", re.I)


_COMMON_CAPS = {"i", "i'm", "i'd", "i'll", "it", "it's", "the", "a", "an", "yes", "no", "sorry", "jason",
                "he", "she", "they", "this", "that", "there", "according", "based", "however", "today",
                "tomorrow", "yesterday", "currently", "right", "unfortunately", "sure", "well", "so", "and",
                "but", "in", "on", "at", "as", "for", "if", "you", "we", "his", "her", "their", "its"}


def grounded(speech: str, web: str, question: str) -> bool:
    """True if every number and name in the answer appears in the search results (or the question).
    A 2B model fills gaps with plausible inventions ("every Saturday at 20:35"); those words are
    never in the results, so they give it away."""
    src = (web + " " + question).lower()
    src_nums = set(re.findall(r"\d+", src))
    for n in re.findall(r"\d+", speech):
        if n not in src_nums:
            return False
    names = [w for w in re.findall(r"\b[A-Z][\w'’-]+", speech) if w.lower() not in _COMMON_CAPS]
    missing = [w for w in names if re.sub(r"['’]s$", "", w).lower() not in src]
    return len(missing) <= 1   # allow one (a paraphrase or a sentence-start word)


def _needs_web(text: str) -> bool:
    if _NEEDS_WEB.search(text):
        return True
    return bool(_FACT_QUESTION.search(text)) and not _LOCAL.search(text) and not _MATH.search(text)


_YES = re.compile(r"^(yes|yeah|yep|yup|sure|ok|okay|please|go ahead|do it|absolutely|of course)( please| thanks| thank you)?$")
_NO = re.compile(r"^(no|nope|nah|no thanks|no thank you|not now|don'?t|leave it|never mind)$")


def _keyword_decision(reply: str) -> Optional[str]:
    r = re.sub(r"[^\w\s']", "", reply.lower()).strip()
    if _YES.match(r):
        return "yes"
    if _NO.match(r):
        return "no"
    return None
