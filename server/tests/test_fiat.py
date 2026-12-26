"""Курсы валют: разбор фраз, пересчёт через рубль, запасной источник."""

from datetime import datetime

import httpx
import pytest

from sfera_server import fiat, replies, rules
from sfera_server.llm import to_parsed

NOW = datetime(2026, 12, 26, 12, 0)
TABLE = {"rub": (1.0, 1.0), "usd": (81.904, 82.0458), "eur": (87.5963, 87.6085), "gel": (31.6856, 32.7),
         "try": (1.5867, 1.5867), "jpy": (0.5254, 0.5254), "uah": (1.8241, 1.8241), "kzt": (0.178, 0.178)}


@pytest.fixture(autouse=True)
def table(monkeypatch):
    monkeypatch.setattr(fiat, "_rates", None)
    monkeypatch.setattr(fiat, "_load", lambda: TABLE)


@pytest.mark.parametrize("text, src, to, amount", [
    ("Какой курс доллара?", ["usd"], None, None),
    ("Почём доллар?", ["usd"], None, None),
    ("Сколько стоит один доллар?", ["usd"], None, None),
    ("Курс доллара к рублю", ["usd"], "rub", None),
    ("Курс евро в рублях", ["eur"], "rub", None),
    ("Курс евро доллар", ["eur"], "usd", None),
    ("Курс доллара и евро", ["usd", "eur"], None, None),
    ("Курс доллара и евро к рублю", ["usd", "eur"], "rub", None),
    ("Курс валют", ["usd", "eur"], None, None),
    ("Сколько рублей в долларе?", ["usd"], "rub", None),
    ("Сколько лари стоит доллар?", ["usd"], "gel", None),
    ("Сколько рублей в ста долларах?", ["usd"], "rub", 100),
    ("Сколько будет сто долларов в лари?", ["usd"], "gel", 100),
    ("Сколько будет 1 000 рублей в лари?", ["rub"], "gel", 1000),
    ("Переведи две тысячи пятьсот рублей в лари", ["rub"], "gel", 2500),
    ("Сколько будет тысяча рублей в лари", ["rub"], "gel", 1000),
    ("Сколько будет $100 в рублях?", ["usd"], "rub", 100),
    ("Сколько будет 100$ в рублях?", ["usd"], "rub", 100),
    ("Пятьдесят евро в долларах", ["eur"], "usd", 50),
    ("Курс турецкой лиры", ["try"], None, None),
    ("Курс белорусского рубля к российскому рублю", ["byn"], "rub", None),
    ("А евро?", ["eur"], None, None),
    ("Курс канадского доллара", ["cad"], None, None),
    # Так эти фразы слышит Whisper small
    ("Сколько будет 100 долларов в Ларе?", ["usd"], "gel", 100),
    ("Какой курс турецкой виры?", ["try"], None, None),
])
def test_rule(text, src, to, amount):
    p = rules.parse(text, NOW)
    assert p.intent == "fiat" and p.slots == {"from": src, "to": to, "amount": amount}


@pytest.mark.parametrize("text", [
    "Доллар", "Сто рублей", "Какой был курс доллара", "Почему доллар вырос в 2010 году", "Почему упал рубль", "Какой будет курс доллара",
    "Какой будет курс доллара завтра", "Кто изображён на долларе", "Сколько стоит хлеб", "Сколько стоит билет в рублях",
    "Сколько будет два плюс два", "Сколько будет 1,5 доллара в рублях", "Какой курс", "Курс новозеландского доллара"])
def test_not_a_rule(text):
    p = rules.parse(text, NOW)
    assert p is None or p.intent != "fiat"


def test_crypto_and_reminders_keep_their_phrases():
    assert rules.parse("Сколько стоит биткоин в рублях", NOW).intent == "crypto"
    assert rules.parse("Напомни в семь вечера отдать сто долларов", NOW).intent == "reminder_set"


@pytest.mark.parametrize("text, said", [
    ("Курс доллара", "Доллар сейчас восемьдесят один рубль девяносто копеек."),
    ("Курс рубля", "Сто рублей — это один доллар двадцать два цента."),
    ("Курс лари", "Лари сейчас тридцать один рубль шестьдесят девять копеек. За день курс упал на три процента."),
    ("Курс доллара к лари", "Доллар сейчас два лари пятьдесят восемь тетри. За день курс вырос на три процента."),
    ("Курс валют", "Доллар сейчас восемьдесят один рубль девяносто копеек. "
                   "Евро сейчас восемьдесят семь рублей шестьдесят копеек."),
    ("Сколько будет сто долларов в лари", "Сто долларов — это двести пятьдесят восемь лари."),
    ("Сколько будет тысяча долларов в рублях", "Тысяча долларов — это восемьдесят одна тысяча девятьсот рублей."),
    ("Сколько будет две гривны в рублях", "Две гривны — это три рубля шестьдесят пять копеек."),
    ("Курс тенге", "Тенге сейчас восемнадцать копеек."),
])
def test_reply(text, said):
    assert replies.build(rules.parse(text, NOW), NOW, "Батуми") == said


def test_missing_currency_comes_from_spare(monkeypatch):
    monkeypatch.setattr(fiat, "_spare", lambda: {"ils": (25.0, 25.0), "usd": (1.0, 1.0)})
    assert replies.build(rules.parse("Курс шекеля", NOW), NOW, "Батуми") == "Шекель сейчас двадцать пять рублей."


def from_llm(**j):
    return replies.build(to_parsed({"intent": "fiat", **j}, NOW), NOW, "Батуми")


def test_llm():
    assert from_llm(currency_from="USD", currency="GEL", amount=1.5) == \
        "Одна целая пять десятых доллара — это три лари восемьдесят восемь тетри."
    assert from_llm(currency_from="USD", amount=1) == "Доллар сейчас восемьдесят один рубль девяносто копеек."
    assert from_llm(currency_from="XXX") == "Курс этой валюты я не знаю."
    assert to_parsed({"intent": "fiat"}, NOW).intent == "none"


def test_sources(monkeypatch):
    monkeypatch.undo()
    fiat._rates = None
    asked = []

    def get(url, **_):
        asked.append(url)
        if url == fiat.CBR_URL and cbr is None:
            raise httpx.ConnectError("нет сети")
        body = cbr if url == fiat.CBR_URL else {"rates": {"USD": 1, "GEL": 2.5, "RUB": 80}}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))
    monkeypatch.setattr(fiat.httpx, "get", get)
    cbr = {"Valute": {"USD": {"Nominal": 1, "Value": 82, "Previous": 81},
                      "AMD": {"Nominal": 100, "Value": 23, "Previous": 22}}}
    t = fiat.rates()
    assert t["usd"] == (82, 81) and t["amd"] == (0.23, 0.22) and t["rub"] == (1.0, 1.0)
    fiat.rates()
    assert len(asked) == 1  # второй раз — из кэша
    fiat._rates, cbr = None, None
    assert fiat.rates()["gel"][0] == 80 / 2.5
    fiat._rates = None
