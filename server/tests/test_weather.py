"""Фразы о погоде: выдуманный почасовой прогноз → что скажет колонка."""

import pytest

from sfera_server import replies, weather, weather_text as wt
from sfera_server.numbers import words_gen

DAYTEMP = [14, 14, 13, 13, 13, 13, 14, 15, 16, 17, 18, 19, 20, 21, 21, 21, 20, 19, 18, 17, 16, 15, 15, 14]


def fc(hour=9, now=None, shift=(0, 0, 0, 0), code=0, rain=None, gust=4.0, feels=0, now_code=None, prob=90, wet_code=61):
    """rain — {час от полуночи сегодня: мм за час ДО него}."""
    hours = {}
    for d in range(4):
        for h in range(24):
            t = DAYTEMP[h] + shift[d]
            k = d * 24 + h
            mm = (rain or {}).get(k, 0.0)
            hours[k] = {"temp": t, "feels": t, "code": wet_code if mm else code, "prob": prob if mm else 5,
                        "rain": mm, "gust": gust(k) if callable(gust) else gust}
    t = DAYTEMP[hour] if now is None else now
    return {"now": {"temp": t, "feels": t + feels, "code": code if now_code is None else now_code, "hour": hour},
            "hours": hours}


def test_words_gen():
    assert [words_gen(n) for n in (0, 1, 2, 3, 4, 7, 12, 21, 26, 40, 101)] == [
        "нуля", "одного", "двух", "трёх", "четырёх", "семи", "двенадцати", "двадцати одного", "двадцати шести",
        "сорока", "ста одного"]


def test_morning_dry():
    assert wt.today(fc(9)) == "Сейчас семнадцать, ясно. Днём до двадцати одного, без дождя."


def test_sky_changes():
    f = fc(9, code=3, now_code=0)
    assert wt.today(f) == "Сейчас семнадцать, ясно. Днём до двадцати одного, пасмурно, без дождя."


def test_afternoon_talks_about_evening():
    assert wt.today(fc(14)) == "Сейчас двадцать один, ясно. К вечеру пятнадцать, без дождя."


def test_evening_talks_about_night():
    r = wt.today(fc(21))
    assert r == "Сейчас пятнадцать, ясно. Ночью до тринадцати, без дождя."


def test_past_rain_is_not_mentioned():
    assert "ождь" not in wt.today(fc(20, rain={9: 3.0, 10: 3.0}))


def test_rain_interval_and_umbrella():
    r = wt.today(fc(9, rain={16: 1.0, 17: 1.0, 18: 1.0, 19: 1.0}))
    assert r == ("Сейчас семнадцать, ясно. Днём до двадцати одного, дождь примерно с трёх дня до семи вечера. "
                 "Возьмите зонт.")


def test_rain_now_until():
    r = wt.today(fc(10, now_code=61, rain={11: 1.0, 12: 1.0, 13: 1.0}))
    assert "Сейчас восемнадцать, небольшой дождь." in r and "дождь примерно до часа дня" in r


def test_rain_now_ends_within_hour():
    r = wt.today(fc(10, now_code=61))
    assert r.endswith("Дождь скоро закончится.") and "без дождя" not in r


def test_uncertain_rain():
    r = wt.day(fc(rain={24 + 15: 0.4}, prob=40), 1)
    assert "Возможен небольшой дождь около двух дня." in r and "зонт" not in r


def test_probable_but_dry_model():
    f = fc()
    f["hours"][24 + 15]["prob"] = 60
    assert "Возможен дождь." in wt.day(f, 1)


def test_intermittent_rain():
    assert "Временами дождь." in wt.day(fc(rain={33: 1.0, 37: 1.0, 41: 1.0}), 1)


def test_all_day_rain():
    r = wt.day(fc(rain={24 + h: 1.0 for h in range(6, 24)}), 1)
    assert "Дождь весь день. Возьмите зонт." in r


def test_night_rain_only():
    r = wt.day(fc(rain={26: 2.0, 27: 2.0}), 1)
    assert "Ночью дождь, днём ясно, без дождя." in r and "зонт" not in r


def test_storm():
    assert "Гроза примерно с пяти до семи вечера." in wt.day(fc(rain={42: 2.0, 43: 2.0}, wet_code=95), 1)


def test_wind():
    assert "Ветрено, порывы до четырнадцати метров в секунду." in wt.today(fc(9, gust=14.2))
    assert "Сильный ветер, порывы до двадцати одного метра в секунду." in wt.day(fc(gust=21), 1)
    assert "ветер" not in wt.today(fc(9)).lower()
    # ветер, который уже стих, не упоминается
    assert "порывы" not in wt.today(fc(18, gust=lambda k: 15 if k < 12 else 3))


def test_feels_like():
    assert wt.today(fc(9, feels=-6)).startswith("Сейчас семнадцать, ощущается как одиннадцать. Ясно.")


def test_night_maximum_is_not_day():
    """Самый тёплый час суток — ночью: «днём» всё равно про день."""
    f = fc(shift=(0, -3, 0, 0))
    f["hours"][26]["temp"] = 25
    assert wt.day(f, 1).startswith("Завтра прохладнее, чем сегодня: днём около восемнадцати, к вечеру двенадцать.")


def test_tomorrow_same():
    assert wt.day(fc(), 1) == "Завтра днём около двадцати одного, к вечеру пятнадцать. Ясно, без дождя."


def test_much_warmer():
    assert wt.day(fc(shift=(0, 9, 0, 0)), 1).startswith("Завтра намного теплее, чем сегодня: днём около тридцати,")


def test_frost_has_signs():
    r = wt.day(fc(shift=(-16, -16, 0, 0)), 1)
    assert r == "Завтра утром минус два градуса, днём около плюс пяти, к вечеру минус один градус. Ясно, без осадков."


def test_snow():
    r = wt.day(fc(shift=(-25, -25, 0, 0), rain={24 + h: 0.3 for h in range(10, 14)}, wet_code=73), 1)
    assert "Небольшой снег примерно с девяти утра до часа дня." in r and "зонт" not in r


@pytest.mark.parametrize("hour", range(24))
def test_every_hour_answers(hour):
    for kw in ({}, {"rain": {k: 1.0 for k in range(0, 96, 5)}}, {"shift": (-20, -20, -20, -20)}):
        f = fc(hour, **kw)
        for r in (wt.today(f), wt.day(f, 1), wt.day(f, 2)):
            assert r.endswith(".") and "  " not in r and ".." not in r and " ." not in r and " ," not in r


def test_parse_uses_local_day():
    j = {"current": {"time": "2026-12-25T23:45", "temperature_2m": 4.6, "apparent_temperature": 1.2, "weather_code": 3},
         "hourly": {"time": ["2026-12-25T23:00", "2026-12-26T00:00"], "temperature_2m": [4.6, None],
                    "apparent_temperature": [1.0, None], "weather_code": [3, None],
                    "precipitation_probability": [None, None], "precipitation": [0.2, None], "wind_gusts_10m": [3, None]}}
    f = wt.parse(j)
    assert f["now"] == {"temp": 5, "feels": 1, "code": 3, "hour": 23}
    assert list(f["hours"]) == [23] and f["hours"][23]["prob"] == 100


def test_city_named_only_when_other(monkeypatch):
    places = {"Батуми": weather.Place("Батуми", 41.6, 41.6), "Москве": weather.Place("Москва", 55.7, 37.6)}
    monkeypatch.setattr(weather, "geocode", places.get)
    monkeypatch.setattr(weather, "forecast", lambda p: fc(9))
    assert replies.weather_reply(None, "now", "Батуми").startswith("Сейчас семнадцать")
    assert replies.weather_reply("Батуми", "today", "Батуми").startswith("Сейчас семнадцать")
    assert replies.weather_reply("Москве", "now", "Батуми").startswith("Сейчас в Москве семнадцать")
    assert replies.weather_reply("Москве", "tomorrow", "Батуми").startswith("Завтра в Москве днём")
    assert replies.weather_reply("Кукуево", "now", "Батуми") == "Не нашла город Кукуево."


def test_board_gets_home_city(monkeypatch):
    """Колонка получает координаты города, не дожидаясь геокодера."""
    import time

    from fastapi.testclient import TestClient

    from sfera_server import app as server
    from sfera_server import weather

    asked = []

    class Reply:
        def raise_for_status(self): pass
        def json(self): return {"results": [{"name": "Тестоград", "latitude": 10.12345, "longitude": 20.98765}]}

    monkeypatch.setattr(weather, "_geo_cache", {})
    monkeypatch.setattr(weather.httpx, "get", lambda *a, **k: asked.append(1) or Reply())
    monkeypatch.setattr(server.CONFIG, "city", "Тестоград")
    c = TestClient(server.app)
    assert "geo" not in c.post("/v1/board", json={"version": "0"}).json()
    for _ in range(100):
        if weather._geo_cache:
            break
        time.sleep(0.01)
    assert c.post("/v1/board", json={"version": "0"}).json()["geo"] == {"lat": 10.12, "lon": 20.99}
    assert len(asked) == 1
