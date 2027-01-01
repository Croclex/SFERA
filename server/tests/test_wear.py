"""«Что надеть?» и «Нужен зонт?»: какие фразы узнаются и что советует колонка."""

import json
from datetime import datetime

import pytest
from test_weather import fc

from sfera_server import dialog, llm, rules, wear

NOW = datetime(2027, 1, 2, 9, 0)


@pytest.mark.parametrize("text, slots", [
    ("Что одеть на улицу?", {"when": "today", "city": None, "wear": "clothes"}),
    ("Что мне надеть завтра?", {"when": "tomorrow", "city": None, "wear": "clothes"}),
    ("Как сегодня одеться?", {"when": "today", "city": None, "wear": "clothes"}),
    ("Как одеться по погоде?", {"when": "today", "city": None, "wear": "clothes"}),
    ("Нужна ли завтра шапка?", {"when": "tomorrow", "city": None, "wear": "clothes"}),
    ("Какую куртку надеть?", {"when": "today", "city": None, "wear": "clothes"}),
    ("Что надеть в Тбилиси завтра?", {"when": "tomorrow", "city": "тбилиси", "wear": "clothes"}),
    ("Что надеть в школу?", {"when": "today", "city": None, "wear": "clothes"}),
    ("Нужен ли зонт?", {"when": "today", "city": None, "wear": "umbrella"}),
    ("Зон, нужен?", {"when": "today", "city": None, "wear": "umbrella"}),
    ("Так нужен зон.", {"when": "today", "city": None, "wear": "umbrella"}),
    ("Так, нет. Я хочу, чтобы ты мне все-таки ответила, нужен зонт или нет.",
     {"when": "today", "city": None, "wear": "umbrella"}),
    ("Завтра в Тбилиси понадобится зонт?", {"when": "tomorrow", "city": "тбилиси", "wear": "umbrella"}),
    ("Брать завтра зонт?", {"when": "tomorrow", "city": None, "wear": "umbrella"}),
])
def test_questions(text, slots):
    p = rules.parse(text, NOW)
    assert (p.intent, p.slots) == ("weather", slots)


@pytest.mark.parametrize("text", ["Что надеть на свадьбу?", "Что надеть в театр?", "Кто придумал зонт?", "Какой зонт нужен для пляжа?", "Сколько зон нужно взять?",
                                  "Как надеть пододеяльник?", "Сколько стоит куртка?"])
def test_not_about_weather(text):
    p = rules.parse(text, NOW)
    assert p is None or "wear" not in p.slots


def test_reminder_is_not_advice():
    assert rules.parse("Напомни завтра в девять взять зонт", NOW).intent == "reminder_set"


def test_usual_weather_has_no_advice():
    assert rules.parse("Какая завтра погода?", NOW).slots == {"when": "tomorrow", "city": None}


def test_history_shows_what_was_asked():
    d = dialog.Dialog()
    d.add("Какая погода?", "weather", "Ясно.", slots={"when": "today"})
    d.add("Нужен зонт?", "weather", "Не нужен.", slots={"wear": "umbrella"})
    assert [json.loads(m["content"])["intent"] for m in d.history() if m["role"] == "assistant"] == ["weather", "umbrella"]


def test_llm():
    p = llm.to_parsed({"intent": "umbrella", "when": "tomorrow"}, NOW)
    assert (p.intent, p.slots) == ("weather", {"when": "tomorrow", "city": None, "wear": "umbrella"})
    assert "wear" not in llm.to_parsed({"intent": "weather"}, NOW).slots


@pytest.mark.parametrize("feels, what", [(30, "самое лёгкое"), (23, "футболку."), (18, "лёгкую кофту"), (13, "лёгкую куртку"),
                                         (8, "Наденьте куртку."), (3, "тёплую куртку и шапку"), (-4, "зимнюю куртку"),
                                         (-15, "пуховик")])
def test_clothes_by_feels(feels, what):
    f = fc(12)
    f["now"].update(temp=feels, feels=feels)
    assert what in wear.reply(f, "today")


def test_dry_day():
    assert wear.reply(fc(12), "today") == "Сейчас двадцать. Наденьте футболку и лёгкую кофту."


def test_rain_and_umbrella():
    f = fc(12, rain={16: 1.0, 17: 1.0, 18: 1.0})
    assert wear.reply(f, "today").endswith("Дождь примерно с трёх дня до шести вечера, возьмите зонт.")
    assert wear.reply(f, "today", "umbrella").startswith("Да, возьмите зонт: дождь примерно")
    assert wear.reply(fc(12), "today", "umbrella") == "Зонт не нужен, дождя не будет."


def test_colder_evening():
    f = fc(14)
    for k in (19, 20, 21):
        f["hours"][k].update(temp=9, feels=8)
    r = wear.reply(f, "today")
    assert "Вечером будет девять, возьмите ещё кофту." in r


def test_tomorrow_and_city():
    assert wear.reply(fc(20), "tomorrow", where=" в Тбилиси").startswith("Завтра днём в Тбилиси двадцать один. Наденьте")


@pytest.mark.parametrize("hour", range(24))
@pytest.mark.parametrize("when", ["now", "today", "tomorrow", "after_tomorrow"])
@pytest.mark.parametrize("kind", ["clothes", "umbrella"])
def test_any_hour(hour, when, kind):
    for shift in (0, -20, -35):
        r = wear.reply(fc(hour, shift=(shift,) * 4, rain={k: 1.0 for k in range(0, 96, 3)},
                          wet_code=73 if shift else 61), when, kind)
        assert r.endswith(".") and "  " not in r
