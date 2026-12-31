"""
fixtures.py - Answer "when is X's next game?" / "how did X do in their last game?" from dated news
by rules instead of the 2B model, which can't reliably tell which of two dated events comes first.

Each article is turned into events (date, opponent, score?) using its publish date to resolve
"tomorrow" / "on Wednesday"; then the earliest event from today onward is the next game and the
latest finished game with a score is the last result. Returns None when unsure, so the LLM path runs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

NEXT_Q = re.compile(r"\b(next|upcoming)\s+(game|match|fixture)|\bplay(ing)?\s+(next|today|tonight)\b|"
                    r"\bwhen (do|does|is|are) .+ play", re.I)
LAST_Q = re.compile(r"\b(last|latest|previous|recent)\s+(game|match|result|fixture)|"
                    r"\bwho won\b.*\b(game|match)\b|\b(score|result) of\b", re.I)

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_SHIFT = {"today": 0, "tonight": 0, "tomorrow": 1, "yesterday": -1, "last night": -1}
_WHEN = re.compile(r"\b(today|tonight|tomorrow|yesterday|last night|monday|tuesday|wednesday|thursday|"
                   r"friday|saturday|sunday)\b", re.I)
_TEAM = r"([A-Z][\w.'À-ſ-]*(?:\s+(?:de\s+|del\s+|la\s+)?[A-Z][\w.'À-ſ-]*){0,3})"
_VS = re.compile(_TEAM + r"\s+(?:vs\.?|v\.?|versus)\s+" + _TEAM, re.I)
_AGAINST = re.compile(r"\b(?:against|face|faces|facing|host|hosts|visit|visits|take on|takes on|"
                      r"meet|meets)\s+(?:[a-z-]+\s+){0,3}?" + _TEAM)
_SCORE = re.compile(r"\b(\d{1,2})\s*[-–]\s*(\d{1,2})\b")
_PREMATCH = re.compile(r"\b(line ?up|preview|team news|prediction|predicted|how to watch|kick-?off|"
                       r"live stream|where to watch|tv channel)\b", re.I)
_WOMEN = re.compile(r"\b(women'?s?|womens|ladies|femen\w*|feminino|uwcl|wsl|liga f|nwsl)\b", re.I)
_NOT_TEAMS = {"La Liga", "Champions League", "Premier League", "Serie", "Bundesliga", "Ligue", "UEFA",
              "Spotify Camp Nou", "Camp Nou", "Match", "Team News", "Expected Lineup"}


@dataclass
class Event:
    day: date
    opponent: str
    score: Optional[str]
    published: date
    outcome: Optional[str] = None
    dated: bool = True     # False: the article never said which day, so don't name one


def _pub(iso: str) -> Optional[date]:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().date()
    except (ValueError, AttributeError):
        return None


_NOISE = {"line", "lineup", "lineups", "expected", "team", "news", "match", "preview", "prediction",
          "and", "live", "player", "ratings", "streaming", "stream", "decision", "before", "kickoff",
          "how", "to", "watch", "with", "where", "tv", "highlights", "confirmed", "predicted", "odds",
          "betting", "tips", "result", "report", "score", "up", "the", "why", "is", "not", "playing"}


def _clean(team: str) -> str:
    """'How to watch Everton' / 'Everton player ratings' / 'Deportivo. With Real' -> 'Everton' etc."""
    toks = re.split(r"[.:;,|]", team)[0].split()
    while toks and toks[0].lower() in _NOISE:
        toks.pop(0)
    out = []
    for t in toks:
        if t.lower() in _NOISE:
            break
        out.append(t)
    return " ".join(out).strip(" '")


# Words many club names share: "Real" alone must not make "Real Avila" look like Real Madrid.
_GENERIC = {"real", "fc", "cf", "ac", "sc", "afc", "club", "city", "united", "athletic", "atletico",
            "sporting", "inter", "deportivo", "racing", "union", "olympique", "borussia", "dynamo"}


def _is_subject(team: str, subject_words: list[str]) -> bool:
    t = team.lower()
    key = [w for w in subject_words if w not in _GENERIC] or subject_words
    return any(w in t for w in key)


_SCORELINE = re.compile(_TEAM + r"\s+(\d{1,2})\s*[-–]\s*(\d{1,2})\s+" + _TEAM)


def _scoreline(text: str, subject_words: list[str]) -> Optional[tuple[str, str, str]]:
    """'Everton 1-1 Liverpool' -> (opponent, score from subject's side, outcome)."""
    for m in _SCORELINE.finditer(text):
        a, ga, gb, b = _clean(m.group(1)), int(m.group(2)), int(m.group(3)), _clean(m.group(4))
        if _is_subject(a, subject_words) and b and not _is_subject(b, subject_words):
            mine, theirs, opp = ga, gb, b
        elif _is_subject(b, subject_words) and a and not _is_subject(a, subject_words):
            mine, theirs, opp = gb, ga, a
        else:
            continue
        res = "won" if mine > theirs else "lost" if mine < theirs else "drew"
        return opp, f"{mine}-{theirs}", res
    return None


def _opponent(text: str, subject_words: list[str]) -> Optional[str]:
    for m in _VS.finditer(text):
        a, b = _clean(m.group(1)), _clean(m.group(2))
        if _is_subject(a, subject_words) and b and not _is_subject(b, subject_words):
            return b
        if _is_subject(b, subject_words) and a and not _is_subject(a, subject_words):
            return a
    for m in _AGAINST.finditer(text):
        t = _clean(m.group(1))
        if t and not _is_subject(t, subject_words) and t not in _NOT_TEAMS and len(t) > 2:
            return t
    return None


def _event_day(text: str, published: date) -> Optional[date]:
    m = _WHEN.search(text)
    if not m:
        return published if _PREMATCH.search(text) else None
    w = m.group(1).lower()
    if w in _SHIFT:
        return published + timedelta(days=_SHIFT[w])
    ahead = (_WEEKDAYS.index(w) - published.weekday()) % 7
    # "Wednesday's 4-1 win" in a past-tense report means the previous Wednesday.
    if _SCORE.search(text) and re.search(r"\b(win|won|beat|lost|defeat|draw|drew|victory)\b", text, re.I):
        return published - timedelta(days=(published.weekday() - _WEEKDAYS.index(w)) % 7)
    return published + timedelta(days=ahead)


def events(hits: list[dict], subject_words: list[str]) -> list[Event]:
    out = []
    for h in hits:
        pub = _pub(h.get("date", ""))
        if not pub:
            continue
        text = f"{h.get('title', '')}. {h.get('body', '')}"
        sl = _scoreline(text, subject_words)
        if sl:   # an explicit "A 2-1 B" is the most reliable thing in a match report
            day = _event_day(text, pub) if _WHEN.search(text) else None
            out.append(Event(day if day and day <= pub else pub, sl[0], sl[1], pub, sl[2],
                             dated=bool(day and day <= pub)))
            continue
        opp = _opponent(text, subject_words)
        day = _event_day(text, pub)
        if not opp or not day:
            continue
        s = _SCORE.search(text)
        score = f"{s.group(1)}-{s.group(2)}" if s and day <= pub else None
        out.append(Event(day, opp, score, pub, _outcome(text, subject_words, score) if score else None,
                         dated=bool(_WHEN.search(text))))
    return out


def _outcome(text: str, subject_words: list[str], score: str) -> Optional[str]:
    """'won' / 'lost' / 'drew' from the subject's point of view, or None if the wording is unclear."""
    a, b = score.split("-")
    if a == b:
        return "drew"
    subj = "|".join(re.escape(w) for w in subject_words)
    t = text.lower()
    if re.search(rf"({subj})[^.]{{0,60}}\b(lost|lose|defeat|beaten|stunned|suffer|fell|crash)", t) or \
       re.search(rf"\b(beat|stun|stunned|shock|defeat|defeated|edge|edged|thrash|thrashed)\b[^.]{{0,25}}({subj})", t):
        return "lost"
    if re.search(rf"({subj})[^.]{{0,60}}\b(beat|won|win|thrash|edge|cruise|victory|put \w+ goals)", t) or \
       re.search(rf"\b(win|victory|triumph)\b[^.]{{0,25}}\b(for|by)\b[^.]{{0,15}}({subj})", t):
        return "won"
    return None


def _when(d: date, today: date) -> str:
    if d == today:
        return "today"
    if d == today + timedelta(days=1):
        return "tomorrow"
    if d == today - timedelta(days=1):
        return "yesterday"
    return f"on {d:%A} the {d.day}{'th' if 11 <= d.day <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(d.day % 10, 'th')}"


def subject_of(query: str) -> tuple[str, list[str]]:
    q = re.sub(r"(\w)['’]s\b", r"\1", query)
    names = re.findall(r"\b[A-Z][\w.À-ſ-]*", q)
    names = [n for n in names if n.lower() not in ("when", "what", "who", "how", "is", "did", "does", "the")]
    words = [n.lower() for n in names if len(n) > 2 and n.upper() != n] or [n.lower() for n in names]
    return " ".join(names), words


def answer(query: str, hits: list[dict], today: Optional[date] = None) -> Optional[str]:
    """Spoken answer for next-game / last-result questions, or None if the news doesn't settle it."""
    today = today or datetime.now().date()
    subject, words = subject_of(query)
    if not words:
        return None
    if not _WOMEN.search(query):   # "Barcelona" means the men's team unless the user says otherwise
        hits = [h for h in hits if not _WOMEN.search(h.get("title", "") + " " + h.get("body", ""))]
    evs = events(hits, words)
    if NEXT_Q.search(query):
        upcoming = [e for e in evs if e.day >= today and not e.score]
        if not upcoming:
            return None
        first = min(upcoming, key=lambda e: (e.day, -e.published.toordinal()))
        later = sorted({e.opponent: e for e in upcoming if e.day > first.day}.values(), key=lambda e: e.day)
        speech = f"{subject} play {first.opponent} {_when(first.day, today)}."
        if later:
            speech += f" After that it's {later[0].opponent} {_when(later[0].day, today)}."
        return speech
    if LAST_Q.search(query):
        done = [e for e in evs if e.score and e.day <= today]
        if not done:
            return None
        last = max(done, key=lambda e: (e.day, e.published))
        # Several reports of one game: the earliest one dates it; a stated outcome beats none.
        same = [e for e in done if e.opponent == last.opponent and e.published >= last.day - timedelta(days=2)]
        last = Event(min(e.day for e in same), last.opponent,
                     next((e.score for e in same if e.outcome), last.score), last.published,
                     next((e.outcome for e in same if e.outcome), None),
                     dated=any(e.dated for e in same))
        hi, lo = sorted(map(int, last.score.split("-")), reverse=True)
        when = _when(last.day, today) if last.dated else "most recently"
        if last.outcome == "won":
            return f"{subject} beat {last.opponent} {hi}-{lo} {when}."
        if last.outcome == "lost":
            return f"{subject} lost {hi}-{lo} to {last.opponent} {when}."
        if last.outcome == "drew":
            return f"{subject} drew {hi}-{lo} with {last.opponent} {when}."
        return f"{subject}'s last game was against {last.opponent} {when}, and it finished {hi}-{lo}."
    return None
