"""
weather.py - Real forecasts from the Open-Meteo REST API (free, no API key), instead of letting the
LLM guess from news articles.

Two HTTP GET calls, both JSON:
  1. geocoding-api.open-meteo.com/v1/search?name=Lisbon      -> latitude / longitude
  2. api.open-meteo.com/v1/forecast?latitude=..&daily=...    -> daily min/max, rain chance
The answer is built from the numbers by code, so it can't be hallucinated.
"""
from __future__ import annotations

import os
import re
from datetime import date, timedelta
from typing import Optional

import httpx

WEATHER_Q = re.compile(r"\b(weather|forecast|rain\w*|snow\w*|sunny|cloudy|umbrella|temperature outside|"
                       r"(hot|cold|warm) (outside|today|tomorrow))\b", re.I)
_CITY = re.compile(r"\b(?:in|at|for)\s+([A-Z][\w'-]+(?:\s+[A-Z][\w'-]+)?)")
DEFAULT_CITY = os.getenv("JASON_CITY", "Tunis")

# WMO weather codes -> words
_CODES = {0: "clear skies", 1: "mostly clear skies", 2: "partly cloudy skies", 3: "overcast skies",
          45: "fog", 48: "fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
          61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
          71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow", 80: "rain showers",
          81: "rain showers", 82: "heavy rain showers", 85: "snow showers", 86: "snow showers",
          95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with hail"}


def _city(text: str) -> str:
    m = _CITY.search(text)
    return m.group(1) if m else DEFAULT_CITY


def answer(text: str) -> Optional[str]:
    """Spoken forecast for 'will it rain tomorrow in Lisbon?' etc., or None if the API fails."""
    city = _city(text)
    day = 1 if re.search(r"\btomorrow\b", text, re.I) else 0
    with httpx.Client(timeout=8) as c:
        g = c.get("https://geocoding-api.open-meteo.com/v1/search",
                  params={"name": city, "count": 1, "language": "en"}).json()
        if not g.get("results"):
            return f"I couldn't find a place called {city}."
        place = g["results"][0]
        f = c.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
            "daily": "weathercode,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "forecast_days": 2}).json()
    d = f["daily"]
    sky = _CODES.get(d["weathercode"][day], "mixed weather")
    hi, lo = round(d["temperature_2m_max"][day]), round(d["temperature_2m_min"][day])
    rain = d["precipitation_probability_max"][day]
    when = "Tomorrow" if day else "Today"
    speech = f"{when} in {place['name']}: {sky}, between {lo} and {hi} degrees"
    if rain is not None:
        speech += f", with a {rain} percent chance of rain"
    return speech + "."


if __name__ == "__main__":
    import sys
    print(answer(" ".join(sys.argv[1:]) or "will it rain tomorrow in Lisbon"))
