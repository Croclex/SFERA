"""Курсы на прошлую дату: разбор дат, даты словами, архивы ЦБ, CoinGecko и Binance."""

from datetime import date, datetime, timezone

import httpx
import pytest

from sfera_server import crypto, dates, fiat, llm, replies, rules

NOW = datetime(2026, 12, 26, 12, 0)
TODAY = NOW.date()


@pytest.mark.parametrize("text, when", [
    ("пятнадцатого марта две тысячи десятого года", "2010-03-15"),
    ("15 марта 2010 года", "2010-03-15"),
    ("15-го марта 2010", "2010-03-15"),
    ("на 15.03.2010", "2010-03-15"),
    ("двадцать первого декабря", "2026-12-21"),
    ("31 декабря", "2025-12-31"),
    ("29 февраля", "2024-02-29"),
    ("первого января двадцатого года", "2020-01-01"),
    ("тридцать первого августа тысяча девятьсот девяносто восьмого года", "1998-08-31"),
    ("третьего мая две тысячи двадцать пятого года", "2025-05-03"),
    ("1 января двухтысячного года", "2000-01-01"),
    ("вчера", "2026-12-25"),
    ("позавчера", "2026-12-24"),
    ("неделю назад", "2026-12-19"),
    ("три дня назад", "2026-12-23"),
    ("месяц назад", "2026-11-26"),
    ("полгода назад", "2026-06-26"),
    ("год назад", "2025-12-26"),
    ("10 лет назад", "2016-12-26"),
    ("в 2017 году", "2017"),
    ("в две тысячи семнадцатом году", "2017"),
    ("в семнадцатом году", "2017"),
    ("в девяносто восьмом году", "1998"),
    ("в 2017", "2017"),
    ("в прошлом году", "2025"),
    ("в марте 2010 года", "2010-03"),
    ("в мае", "2026-05"),
    ("в прошлом месяце", "2026-11"),
    ("1 января 2030 года", "2030-01-01"),
    ("на начало 2018 года", "2018-01-01"),
    ("на конец 2018 года", "2018-12-31"),
    ("в начале две тысячи девятнадцатого года", "2019-01-01"),
    ("в конце марта 2020 года", "2020-03-31"),
    ("на начало года", "2026-01-01"),
    ("в конце прошлого года", "2025-12-31"),
])
def test_extract(text, when):
    got, rest = dates.extract("сколько стоил доллар " + text, TODAY)
    assert (got, rest) == (when, "сколько стоил доллар")


@pytest.mark.parametrize("text", [
    "сколько будет 2000 рублей в лари", "сколько стоит доллар", "сколько будет сто долларов в рублях",
    "какой сегодня день"])
def test_no_date(text):
    assert dates.extract(text, TODAY) == (None, text)


@pytest.mark.parametrize("when, said", [
    ("2010-03-15", "пятнадцатого марта две тысячи десятого года"),
    ("2026-03-23", "двадцать третьего марта"),
    ("2026-12-25", "вчера"),
    ("1998-08-31", "тридцать первого августа тысяча девятьсот девяносто восьмого года"),
    ("2000-01-30", "тридцатого января двухтысячного года"),
    ("2017", "в две тысячи семнадцатом году"),
    ("2023-08", "в августе две тысячи двадцать третьего года"),
    ("2026-05", "в мае"),
])
def test_when_words(when, said):
    assert dates.when_words(when, TODAY) == said


CBR = {date(2010, 3, 15): {"rub": 1.0, "usd": 29.3897, "eur": 40.1, "gel": 17.0},
       date(2025, 12, 26): {"rub": 1.0, "usd": 80.0, "eur": 90.0, "gel": 30.0, "uah": 1.9},
       date(2017, 1, 1): {"rub": 1.0, "usd": 60.6569}, date(2017, 12, 31): {"rub": 1.0, "usd": 57.6002},
       date(2017, 8, 17): {"rub": 1.0, "usd": 59.0},
       date(2026, 1, 1): {"rub": 1.0, "usd": 78.0}, TODAY: {"rub": 1.0, "usd": 81.904}}


@pytest.fixture
def net(monkeypatch):
    """Архив ЦБ, история CoinGecko и свечи Binance: биткоин торгуется с 17.08.2017."""
    crypto._past_usd.clear()
    crypto._prices.clear()
    calls = []
    monkeypatch.setattr(fiat, "archive", lambda d: CBR.get(d, {}))

    def get(path, params):
        calls.append(params.get("date", path))
        if gecko_down:
            raise httpx.ConnectError("лимит")
        if path == "/simple/price":
            return {"bitcoin": {"usd": 49108, "usd_24h_change": -1.8}}
        return {"market_data": {"current_price": {"usd": 73598.67}}}
    gecko_down = []
    monkeypatch.setattr(crypto, "_get", get)

    def candles(url, params, timeout):
        calls.append(params["symbol"])
        at = max(params["startTime"], int(datetime(2017, 8, 17, tzinfo=timezone.utc).timestamp() * 1000))
        body = [[at, "1", "1", "1", "4285.08" if at < 1504e9 else "13716.36"]] if params["symbol"] == "BTCUSDT" else {}
        return httpx.Response(200 if body else 400, json=body, request=httpx.Request("GET", url))
    monkeypatch.setattr(crypto.httpx, "get", candles)
    calls_and_switch = type("Net", (), {"calls": calls, "gecko_down": gecko_down})
    return calls_and_switch


def ask(text):
    return replies.build(rules.parse(text, NOW), NOW, "Батуми")


@pytest.mark.parametrize("text, said", [
    ("Какой был курс доллара пятнадцатого марта две тысячи десятого года?",
     "Пятнадцатого марта две тысячи десятого года доллар стоил двадцать девять рублей тридцать девять копеек."),
    ("Курс доллара и евро 15 марта 2010 года",
     "Пятнадцатого марта две тысячи десятого года доллар стоил двадцать девять рублей тридцать девять копеек. "
     "Евро стоил сорок рублей десять копеек."),
    ("Сколько стоила гривна год назад",
     "Двадцать шестого декабря две тысячи двадцать пятого года гривна стоила один рубль девяносто копеек."),
    ("Сколько стоил рубль в долларах год назад",
     "Двадцать шестого декабря две тысячи двадцать пятого года сто рублей стоили один доллар двадцать пять центов."),
    ("Сколько было сто долларов в лари год назад",
     "Двадцать шестого декабря две тысячи двадцать пятого года сто долларов стоили двести шестьдесят семь лари."),
    ("Курс доллара в 2017 году",
     "В две тысячи семнадцатом году доллар: в начале года шестьдесят рублей шестьдесят шесть копеек, "
     "в конце года пятьдесят семь рублей шестьдесят копеек."),
    ("Курс доллара в 2026 году",
     "В две тысячи двадцать шестом году доллар: в начале года семьдесят восемь рублей, "
     "сейчас восемьдесят один рубль девяносто копеек."),
    ("Курс доллара 1 января 1980 года",
     "Первого января тысяча девятьсот восьмидесятого года: такого курса у меня нет."),
    ("Курс доллара 1 января 2030 года", "Будущих курсов я не знаю."),
])
def test_fiat(net, text, said):
    assert ask(text) == said


def test_impossible_date_is_not_a_rule():
    assert rules.parse("Курс доллара 31 февраля 2020 года", NOW) is None


def test_crypto(net):
    assert ask("Сколько стоил биткоин первого июня") == \
        "Первого июня биткоин стоил семьдесят три тысячи шестьсот долларов."
    assert net.calls == ["01-06-2026"]
    ask("Сколько стоил биткоин первого июня")
    assert len(net.calls) == 1  # прошлое не меняется — из кэша
    # Год, когда торги ещё не начались: с первого дня, который есть
    assert ask("Сколько стоил биткоин в 2017 году") == (
        "В две тысячи семнадцатом году биткоин: семнадцатого августа четыре тысячи "
        "двести восемьдесят пять долларов, в конце года тринадцать тысяч семьсот долларов.")
    assert ask("Сколько стоил биткоин 1 марта 2015 года") == \
        "Первого марта две тысячи пятнадцатого года: такого курса у меня нет."
    assert ask("Сколько стоил биткоин в рублях 17 августа 2017 года") == \
        "Семнадцатого августа две тысячи семнадцатого года биткоин стоил двести пятьдесят три тысячи рублей."


def test_gecko_down_asks_binance(net):
    net.gecko_down.append(1)
    assert ask("Сколько стоил биткоин вчера") == "Вчера биткоин стоил тринадцать тысяч семьсот долларов."
    with pytest.raises(httpx.ConnectError):
        ask("Сколько стоил эфир вчера")


def test_llm_date(net):
    p = llm.to_parsed({"intent": "fiat", "currency_from": "USD", "date": "2010-03-15"}, NOW)
    assert replies.build(p, NOW, "Батуми").endswith("доллар стоил двадцать девять рублей тридцать девять копеек.")
    assert "date" not in llm.to_parsed({"intent": "crypto", "coin": "BTC", "date": "вчера"}, NOW).slots
    assert "date" not in llm.to_parsed({"intent": "crypto", "coin": "BTC", "date": "2020-02-31"}, NOW).slots
    assert llm.system(NOW).endswith("Сегодня 2026-12-26.")


def test_archive_xml(monkeypatch):
    fiat._archive.clear()
    xml = ('<?xml version="1.0" encoding="windows-1251"?><ValCurs Date="31.12.2016"><Valute><CharCode>USD</CharCode>'
           '<Nominal>1</Nominal><Name>Доллар</Name><Value>60,6569</Value></Valute><Valute><CharCode>UAH</CharCode>'
           '<Nominal>10</Nominal><Name>Гривен</Name><Value>22,3826</Value></Valute></ValCurs>').encode("cp1251")

    def get(url, params, **_):
        req = httpx.Request("GET", url)
        if url == fiat.ARCHIVE_URL:
            assert params == {"date_req": "01/01/2017"}
            return httpx.Response(200, content=xml, request=req)
        return httpx.Response(200, json=[{"currencies": [{"code": "USD", "quantity": 1, "rate": 2.6468}]}], request=req)
    monkeypatch.setattr(fiat.httpx, "get", get)
    t = fiat.archive(date(2017, 1, 1))
    assert t["usd"] == 60.6569 and round(t["uah"], 5) == 2.23826 and round(t["gel"], 3) == 22.917
    fiat._archive.clear()
