"""Погода через Open-Meteo (бесплатно, без ключа). Ответы кэшируются, чтобы
не дёргать сервис на каждый вопрос.

Город из фразы приходит в предложном падеже («в Москве»): pymorphy3 приводит
его к именительному для геокодера и обратно — для ответа («в Москве»).
"""

import threading
import time
from dataclasses import dataclass

import httpx
import pymorphy3

GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
FORECAST_TTL_S = 600

_morph = pymorphy3.MorphAnalyzer()
_lock = threading.Lock()
_geo_cache: dict[str, "Place | None"] = {}
_fc_cache: dict[tuple, tuple[float, dict]] = {}

# Коды погоды WMO → описание (именительный падеж, годится после запятой)
WMO = {
    0: "ясно", 1: "преимущественно ясно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "туман с изморозью",
    51: "слабая морось", 53: "морось", 55: "сильная морось", 56: "ледяная морось", 57: "ледяная морось",
    61: "небольшой дождь", 63: "дождь", 65: "сильный дождь", 66: "ледяной дождь", 67: "сильный ледяной дождь",
    71: "небольшой снег", 73: "снег", 75: "сильный снег", 77: "снежная крупа",
    80: "небольшой ливень", 81: "ливень", 82: "сильный ливень", 85: "снегопад", 86: "сильный снегопад",
    95: "гроза", 96: "гроза с градом", 99: "сильная гроза с градом",
}


@dataclass
class Place:
    name: str  # именительный падеж, как в геокодере: «Москва»
    lat: float
    lon: float


def _inflect_word(word: str, case: str) -> str:
    """Слово (или слово-через-дефис) в нужный падеж; географические названия
    предпочтительнее. Несклоняемые («Тбилиси») остаются как есть."""
    parses = _morph.parse(word)
    geo = [p for p in parses if "Geox" in p.tag] or parses
    p = geo[0]
    if case == "nomn":
        return p.normal_form if "Geox" in p.tag or p.tag.POS in ("NOUN", "ADJF") else word
    f = p.inflect({case})
    return f.word if f else word


def _titled(s: str) -> str:
    return "-".join(part[:1].upper() + part[1:] for part in s.split("-"))


def nominative(city: str) -> str:
    return " ".join(_titled(_inflect_word(w, "nomn")) for w in city.lower().split())


def prepositional(city: str) -> str:
    """«Москва» → «Москве», «Тбилиси» → «Тбилиси», «Нижний Новгород» → «Нижнем Новгороде»."""
    return " ".join(_titled(_inflect_word(w, "loct")) for w in city.lower().split())


def geocode(city: str) -> Place | None:
    key = city.lower().strip()
    with _lock:
        if key in _geo_cache:
            return _geo_cache[key]
    place = None
    for name in dict.fromkeys([nominative(city), city]):  # сначала именительный, потом как сказано
        r = httpx.get(GEO_URL, params={"name": name, "count": 1, "language": "ru", "format": "json"}, timeout=10)
        r.raise_for_status()
        res = r.json().get("results") or []
        if res:
            place = Place(res[0]["name"], res[0]["latitude"], res[0]["longitude"])
            break
    with _lock:
        _geo_cache[key] = place
    return place


def forecast(place: Place) -> dict:
    """Текущая погода и на 3 дня: {"now": {temp, code}, "days": [{max, min, code}, …]}."""
    key = (round(place.lat, 3), round(place.lon, 3))
    with _lock:
        hit = _fc_cache.get(key)
        if hit and time.time() - hit[0] < FORECAST_TTL_S:
            return hit[1]
    r = httpx.get(FORECAST_URL, params={
        "latitude": place.lat, "longitude": place.lon,
        "current": "temperature_2m,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min",
        "timezone": "auto", "forecast_days": 3,
    }, timeout=10)
    r.raise_for_status()
    j = r.json()
    d = j["daily"]
    data = {
        "now": {"temp": round(j["current"]["temperature_2m"]), "code": j["current"]["weather_code"]},
        "days": [{"max": round(d["temperature_2m_max"][i]), "min": round(d["temperature_2m_min"][i]),
                  "code": d["weather_code"][i]} for i in range(len(d["time"]))],
    }
    with _lock:
        _fc_cache[key] = (time.time(), data)
    return data


def describe(code: int) -> str:
    return WMO.get(code, "без осадков")
