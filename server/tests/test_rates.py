"""Сравнение курсов между датами и продолжение разговора о курсе."""

from datetime import date, datetime

import pytest

from sfera_server import crypto, dates, fiat, llm, replies, rules
from sfera_server.dialog import Dialog

NOW = datetime(2026, 12, 26, 12, 0)
TODAY = NOW.date()
A, B = "2018-01-01", "2019-01-01"
BTC = {date(2018, 1, 1): 13380.0, date(2019, 1, 1): 3797.14, date(2026, 12, 19): 45700.0, date(2026, 12, 25): 50000.0,
       date(2025, 12, 26): 88000.0, date(2018, 12, 31): 3702.9}
RUB = {date(2026, 12, 19): 83.45, TODAY: 81.904, date(2018, 1, 1): 57.6, date(2019, 1, 1): 69.47}


@pytest.fixture(autouse=True)
def net(monkeypatch):
    def past(cid, symbols, day, last, today):
        if day == date(2017, 1, 1) and last >= date(2017, 8, 17):
            return 4285.08, date(2017, 8, 17)
        return (BTC[day], day) if day in BTC and cid == "bitcoin" else None
    monkeypatch.setattr(crypto, "past_usd", past)
    monkeypatch.setattr(crypto, "prices", lambda ids, cur: {i: (49108.0, -1.8) for i in ids})
    monkeypatch.setattr(fiat, "archive", lambda d: {"rub": 1.0, "usd": RUB[d], "gel": 30.0} if d in RUB else {})
    monkeypatch.setattr(fiat, "rates", lambda: {"rub": (1.0, 1.0), "usd": (81.904, 82.0)})


@pytest.mark.parametrize("text, a, b", [
    ("Насколько упал биткоин с начала 2018 до начала 2019 года?", A, B),
    ("Насколько сильно упал виткоин с 18 на 19 год в процентах?", A, B),
    ("Как изменилась цена биткоина с 2018 по 2019 год", A, B),
    ("Разница курса биткоина между 1 января 2018 года и 1 января 2019 года", A, B),
    ("Насколько вырос биткоин за год?", "2025-12-26", None),
    ("Как изменился курс биткоина за последнюю неделю?", "2026-12-19", None),
    ("Как изменился курс биткоина за последние три месяца?", "2026-09-26", None),
    ("Курс биткоина за неделю", "2026-12-19", None),
    ("На сколько процентов упал биткоин за 2018 год", A, "2018-12-31"),
    ("Как изменился биткоин с 1 января", "2026-01-01", None),
    ("Как изменился биткоин с 1 января по 1 июня 2020 года", "2020-01-01", "2020-06-01"),
    ("Как изменился биткоин с 1 по 15 марта 2020 года", "2020-03-01", "2020-03-15"),
    ("Насколько вырос биткоин?", "2026-12-25", None),
])
def test_change_rule(text, a, b):
    p = rules.parse(text, NOW)
    assert p.intent == "crypto" and p.slots == {"coins": ["bitcoin"], "currency": "usd", "date": a, "date_to": b,
                                                "change": True}


@pytest.mark.parametrize("text", [
    "Почему упал биткоин", "Вырастет ли биткоин за год", "Как изменилась погода за неделю", "Как изменилась цена",
    "На начало 2019 года", "Сколько процентов жира в молоке", "Он упал"])
def test_not_a_rule(text):
    p = rules.parse(text, NOW)
    assert p is None or p.intent not in ("crypto", "fiat")


def test_two_dates_without_change():
    for t in ("Сколько стоил биткоин на начало 2018 и 2019 годов?", "Сколько стоил биткоин на начало 18 и 19 годов?",
              "Сколько стоил биткоин на начало 2018 года и сколько он стоил на начало 2019 года?"):
        p = rules.parse(t, NOW)
        assert p.slots == {"coins": ["bitcoin"], "currency": "usd", "date": A, "date_to": B}
        assert replies.build(p, NOW, "Б") == (
            "Первого января две тысячи восемнадцатого года биткоин стоил тринадцать тысяч четыреста долларов. "
            "Первого января две тысячи девятнадцатого года биткоин стоил три тысячи семьсот девяносто семь долларов.")


class Talk:
    def __init__(self):
        self.d = Dialog()

    def __call__(self, text):
        p = rules.parse(text, NOW, self.d.quotes())
        reply = replies.build(p, NOW, "Б") if p else None
        if p and p.intent != "none":
            self.d.add(text, p.intent, reply, slots=p.slots)
        return reply


DOWN = ("Биткоин подешевел на семьдесят два процента: первого января две тысячи восемнадцатого года — тринадцать тысяч "
        "четыреста долларов, первого января две тысячи девятнадцатого года — три тысячи семьсот девяносто семь долларов.")


@pytest.mark.parametrize("talk", [
    ["Сколько стоил биткоин на начало 2018 года?", "Сколько стоил биткоин на начало 2019 года?",
     "Как изменил сцена в процентах?"],
    ["Сколько стоил биткоин на начало 2018 года?", "Сколько он стоял на начало 2019 года?",
     "Как изменилась цена в процентном соотношении?"],
    ["Сколько стоил биткоин в 2018 году, на начало года?",
     "А сколько он стал стоить в 2019 году на начало? И как изменил сцена в процентном соотношении?"],
    ["Сколько стоил биткоин на начало 2018 года?",
     "Сколько стал стоить биткоин на начало 2019 года? И как изменилась цена в процентах?"],
    ["Сколько стоил биткоин на начало 2018 и 2019 годов?", "А насколько он упал?"],
])
def test_talk_from_log(talk):
    t = Talk()
    assert [t(x) for x in talk][-1] == DOWN


def test_follow_ups():
    t = Talk()
    t("Какой курс биткоина?")
    assert t("А как изменился курс за неделю?") == (
        "Биткоин подорожал на семь целых пять десятых процента: девятнадцатого декабря — сорок пять тысяч семьсот "
        "долларов, сейчас — сорок девять тысяч сто долларов.")
    assert t("А вчера?") == "Вчера биткоин стоил пятьдесят тысяч долларов."
    t("Поставь таймер на пять минут")
    assert t("А как изменилась цена?") is None  # разговор ушёл на другое


def test_follow_up_forgotten_after_pause():
    d = Dialog(ttl_s=300)
    d.add("курс биткоина", "crypto", "", now=100, slots={"coins": ["bitcoin"], "currency": "usd"})
    assert len(d.quotes(now=200)) == 1 and d.quotes(now=500) == []
    d.clear()
    assert d.quotes(now=200) == []


def ask(text):
    return replies.build(rules.parse(text, NOW), NOW, "Б")


def test_fiat_change():
    assert ask("Как изменился курс доллара за неделю") == (
        "Доллар подешевел на одну целую девять десятых процента: девятнадцатого декабря — восемьдесят три рубля "
        "сорок пять копеек, сейчас — восемьдесят один рубль девяносто копеек.")
    assert ask("Насколько упал рубль с начала 2018 до начала 2019 года") == (
        "Сто рублей подешевели на семнадцать процентов: первого января две тысячи восемнадцатого года — один доллар "
        "семьдесят четыре цента, первого января две тысячи девятнадцатого года — один доллар сорок четыре цента.")


def test_change_without_data():
    assert ask("Насколько вырос биткоин с начала 2015 до начала 2018 года") == \
        "Первого января две тысячи пятнадцатого года: такого курса у меня нет."
    assert ask("Насколько вырос биткоин с начала 2017 до начала 2018 года").startswith(
        "Биткоин подорожал примерно в три раза: семнадцатого августа две тысячи семнадцатого года — четыре тысячи")


@pytest.mark.parametrize("p, said", [
    (0.01, "в цене почти не изменилась"), (0.5, "подорожала на ноль целых пять десятых процента"),
    (-1.1, "подешевела на одну целую одну десятую процента"), (3.0, "подорожала на три процента"),
    (150, "подорожала на сто пятьдесят процентов"), (900, "подорожала примерно в десять раз")])
def test_shift(p, said):
    assert dates._shift(p, "f") == said


def test_llm_change():
    j = {"intent": "crypto", "coin": "BTC", "coin_name": "биткоин"}
    p = llm.to_parsed({**j, "change": True, "date": B, "date_to": A}, NOW)
    assert replies.build(p, NOW, "Б") == DOWN and p.slots["coins"] == ["bitcoin"]
    assert llm.to_parsed({**j, "change": True}, NOW).slots["date"] == "2026-12-25"
    assert llm.to_parsed({**j, "date": A, "date_to": B}, NOW).slots["date_to"] == B
    assert "date_to" not in llm.to_parsed({**j, "date_to": B}, NOW).slots
