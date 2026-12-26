"""Курс криптовалют: разбор фраз, цена словами, выбор монеты по тикеру."""

from datetime import datetime

import httpx
import pytest

from sfera_server import crypto, replies, rules
from sfera_server.llm import to_parsed
from sfera_server.numbers import words

NOW = datetime(2026, 12, 26, 12, 0)


@pytest.fixture(autouse=True)
def net(monkeypatch):
    """Вместо сети — таблица цен; calls — что спросили."""
    crypto._prices.clear()
    crypto._found.clear()
    table = {"bitcoin": (49108, -1.82), "ethereum": (1566.8, 0.2), "pepe": (3.89e-06, -1.3), "fake-coin": (5.0, 3.0)}
    calls = []

    def get(path, params):
        calls.append((path, params))
        if path == "/search":
            return {"coins": [
                {"id": "scam", "symbol": "FAKE", "name": "Fake", "market_cap_rank": None},
                {"id": "small", "symbol": "FAKE", "name": "Small", "market_cap_rank": 900},
                {"id": "fake-coin", "symbol": "FAKE", "name": "Fake Coin", "market_cap_rank": 200},
                {"id": "other", "symbol": "FAKER", "name": "Faker", "market_cap_rank": 5}]}
        return {i: {k: v for c in params["vs_currencies"].split(",")
                    for k, v in ((c, table[i][0]), (f"{c}_24h_change", table[i][1]))}
                for i in params["ids"].split(",") if i in table}
    monkeypatch.setattr(crypto, "_get", get)
    return calls


@pytest.mark.parametrize("text, coins, cur", [
    ("Какой курс биткоина?", ["bitcoin"], "usd"),
    ("Сколько сейчас стоит биткойн?", ["bitcoin"], "usd"),
    ("Сколько стоит один бит-коин?", ["bitcoin"], "usd"),
    ("Почём эфир?", ["ethereum"], "usd"),
    ("Курс эфириума в рублях", ["ethereum"], "rub"),
    ("Курс биткоина к доллару", ["bitcoin"], "usd"),
    ("Сколько стоит биткоин в лари?", ["bitcoin"], "gel"),
    ("Скажи, пожалуйста, курс биткоина и эфира", ["bitcoin", "ethereum"], "usd"),
    ("Курс криптовалют", ["bitcoin", "ethereum"], "usd"),
    ("Какой курс криптовалюты солана?", ["solana"], "usd"),
    ("Цена биткоин кэш", ["bitcoin-cash"], "usd"),
    ("А эфир?", ["ethereum"], "usd"),
    ("Биткоин", ["bitcoin"], "usd"),
    # Так эти фразы слышит Whisper small
    ("Какой курс саланы?", ["solana"], "usd"),
    ("По чем биткаин?", ["bitcoin"], "usd"),
    ("Сколько стоит биткоин рублях?", ["bitcoin"], "rub"),
    ("Какой курс Доджкейна?", ["dogecoin"], "usd"),
])
def test_rule(text, coins, cur):
    p = rules.parse(text, NOW)
    assert p.intent == "crypto" and p.slots == {"coins": coins, "currency": cur}


@pytest.mark.parametrize("text", [
    "Сколько стоил биткоин в 2017 году", "Стоит ли покупать биткоин", "Сколько всего биткоинов", "Кто придумал биткоин",
    "Какой курс доллара", "Какой курс", "Эфир", "Курс криптовалюты пепе", "Какая криптовалюта самая дорогая",
    "Какой был курс биткоина вчера", "Сколько стоит монета"])
def test_not_a_rule(text):
    p = rules.parse(text, NOW)
    assert p is None or p.intent != "crypto"


def test_radio_is_still_radio():
    assert rules.parse("Включи радио Эфир", NOW).intent == "radio_play"


@pytest.mark.parametrize("v, cur, said", [
    (49108, "usd", "сорок девять тысяч сто долларов"),
    (1566.8, "usd", "тысяча пятьсот шестьдесят семь долларов"),
    (3932456, "rub", "три миллиона девятьсот тридцать тысяч рублей"),
    (59.92, "usd", "пятьдесят девять долларов девяносто два цента"),
    (0.9993, "usd", "один доллар"),
    (0.999326, "usd", "один доллар"),
    (99.999, "usd", "сто долларов"),
    (0.7258, "usd", "семьдесят три цента"),
    (0.0492, "usd", "четыре целых девять десятых цента"),
    (0.0999, "usd", "десять центов"),
    (2.41, "uah", "две гривны сорок одна копейка"),
    (3.89e-06, "usd", "за один доллар дают примерно двести пятьдесят семь тысяч монет"),
])
def test_money(v, cur, said):
    assert crypto.money(v, cur) == said


def test_millions():
    assert words(1_000_000) == "миллион"
    assert words(2_021_005) == "два миллиона двадцать одна тысяча пять"
    assert words(5_000_000_000) == "пять миллиардов"


def ask(text):
    return replies.build(rules.parse(text, NOW), NOW, "Батуми")


def test_replies():
    assert ask("курс биткоина") == \
        "Биткоин сейчас сорок девять тысяч сто долларов. За сутки курс упал на два процента."
    assert ask("курс эфира") == \
        "Эфир сейчас тысяча пятьсот шестьдесят семь долларов. За сутки курс почти не изменился."
    assert ask("курс крипты") == ("Биткоин: сорок девять тысяч сто долларов, за сутки минус два процента. "
                                  "Эфир: тысяча пятьсот шестьдесят семь долларов, за сутки без изменений.")


def from_llm(**j):
    return replies.build(to_parsed({"intent": "crypto", **j}, NOW), NOW, "Батуми")


def test_llm_coin(net):
    assert from_llm(coin="PEPE", coin_name="Пепе") == \
        "Пепе: за один доллар дают примерно двести пятьдесят семь тысяч монет. За сутки курс упал на один процент."
    assert not any(p == "/search" for p, _ in net)  # знакомый тикер — без поиска
    # Одинаковый тикер: самая крупная из точных совпадений, без места в рейтинге — мимо
    assert from_llm(coin="fake", coin_name="фейк") == "Фейк сейчас пять долларов. За сутки курс вырос на три процента."
    assert from_llm(coin="FAKE", coin_name="Fake", currency="xxx").startswith("Эта монета сейчас пять долларов.")


def test_llm_unknown_coin():
    assert from_llm(coin="qwerty", coin_name="кверти") == "Не нашла криптовалюту кверти."
    assert to_parsed({"intent": "crypto", "coin": None}, NOW).intent == "none"


def test_cache_and_stale_price(net, monkeypatch):
    ask("курс биткоина")
    ask("курс биткоина")
    ask("сколько стоит эфир в рублях")
    assert len(net) == 1  # частые монеты во всех валютах — одним запросом

    def fail(path, params):
        raise httpx.ConnectError("нет сети")
    monkeypatch.setattr(crypto, "_get", fail)
    at, *rest = crypto._prices["bitcoin", "usd"]
    crypto._prices["bitcoin", "usd"] = (at - 300, *rest)
    assert ask("курс биткоина").startswith("Биткоин сейчас")
    crypto._prices["bitcoin", "usd"] = (at - 3600, *rest)
    with pytest.raises(httpx.ConnectError):
        ask("курс биткоина")
