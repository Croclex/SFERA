"""Курс криптовалют через CoinGecko (бесплатно, без ключа).

Частые монеты узнаёт правило (find) — без LLM. Любую другую называет LLM:
тикер и русское имя, а монету по тикеру находит поиск CoinGecko. Цена всегда
берётся из сети, а не из памяти модели.

Цена на прошлую дату: последний год — CoinGecko, раньше — дневные свечи
Binance (биткоин с августа 2017), не доллары — через архив ЦБ.
"""

import re
import threading
import time
from datetime import date, datetime, timedelta, timezone

import httpx

from . import dates, fiat
from . import money as _money
from .money import round_sig
from .numbers import normalize, with_unit

API = "https://api.coingecko.com/api/v3"
PRICE_TTL_S = 60
STALE_S = 900  # сервис не ответил (лимит запросов) — годится цена не старше 15 минут

# id в CoinGecko: (как произнести, тикеры и английские имена, как это слышит Whisper)
_END = r"(?:а|у|ом|е)?"
COINS: dict[str, tuple[str, set[str], str]] = {
    "bitcoin": ("биткоин", {"btc", "xbt"}, rf"[бв]ит ?к[оа][ий]н{_END}|битк(?:а|у|ом)|биток"),
    "ethereum": ("эфир", {"eth", "ether"}, rf"эфир{_END}|э[фх]ириум{_END}|эфирум{_END}|этериум{_END}"),
    "solana": ("солана", {"sol"}, r"с[оа]лан(?:а|ы|у|ой|е)"),
    "ripple": ("риппл", {"xrp"}, rf"рипп?л{_END}|рипп?ел{_END}|рипп?ль|рипп?ля"),
    "binancecoin": ("бинанс коин", {"bnb"}, rf"бинанс ?ко[ий]н{_END}|б[иэ] ?эн ?б[иэ]"),
    "dogecoin": ("доджкоин", {"doge"}, rf"(?:додж|доги|догги|дог|доге) ?к[оеэ][ий]н{_END}"),
    "the-open-network": ("тонкоин", {"ton", "toncoin", "gram"}, rf"тон ?ко[ий]н{_END}"),
    "tron": ("трон", {"trx"}, r""),
    "tether": ("тезер", {"usdt"}, rf"(?:тезер|тизер|тетер){_END}"),
    "usd-coin": ("ю эс ди коин", {"usdc"}, r""),
    "litecoin": ("лайткоин", {"ltc"}, rf"лайт ?ко[ий]н{_END}"),
    "cardano": ("кардано", {"ada"}, r"кардано"),
    "monero": ("монеро", {"xmr"}, r"монеро"),
    "polkadot": ("полкадот", {"dot"}, rf"полкадот{_END}|полька ?дот{_END}"),
    "shiba-inu": ("шиба ину", {"shib"}, r"шиба ?ину"),
    "avalanche-2": ("аваланч", {"avax", "avalanche"}, rf"аваланч{_END}"),
    "chainlink": ("чейнлинк", {"link"}, rf"чейн ?линк{_END}"),
    "stellar": ("стеллар", {"xlm"}, rf"стелл?ар{_END}"),
    "bitcoin-cash": ("биткоин кэш", {"bch"}, rf"бит ?ко[ий]н{_END} к[эе]ш{_END}"),
    "polygon-ecosystem-token": ("полигон", {"pol", "matic", "polygon"}, r""),
    "pepe": ("пепе", set(), r""),
    "notcoin": ("ноткоин", {"not"}, rf"нот ?ко[ий]н{_END}"),
    "hyperliquid": ("гиперликвид", {"hype"}, r""),
    "near": ("ниар", {"near protocol"}, r""),
    "sui": ("суи", set(), r""),
    "zcash": ("зикэш", {"zec"}, r""),
}
# «Биткоин кэш» проверяется раньше, чем «биткоин»
_COIN_RE = re.compile(r"\b(?:" + "|".join(
    f"(?P<c{i}>{rx})" for i, (_, _, rx) in sorted(enumerate(COINS.values()), key=lambda x: x[1][0] != "биткоин кэш") if rx)
    + r")\b")
_IDS = list(COINS)
_BY_TICKER = {t: cid for cid, (_, tickers, _) in COINS.items() for t in {cid, *tickers}}

# В чём называть цену: код → «за … дают столько-то монет»
CURRENCIES = {"usd": "один доллар", "eur": "один евро", "rub": "один рубль", "gel": "один лари", "uah": "одну гривну",
              "try": "одну лиру"}
_CUR_RE = re.compile(r"\b(?:(?:в|к|по отношению к) )?(?:(?P<usd>доллар\w*|бакс\w*)|(?P<eur>евро)|(?P<rub>рубл\w+)|"
                     r"(?P<gel>лари)|(?P<uah>гривн\w+)|(?P<try>лир\w+))\b")
# Правило берёт фразу, только если в ней нет ничего, кроме этих слов: «сколько
# стоил биткоин в 2017», «стоит ли покупать эфир» — вопросы для LLM
_FILLER = set("какой какая какие каков какова курс в курсы цена цену цены стоимость почем по чем сколько стоит стоят сейчас "
              "сегодня текущий текущая у на за и а ну что с как там дела один одного одна 1 скажи подскажи назови "
              "покажи узнай мне пожалуйста сфера криптовалюта криптовалюты криптовалют криптовалюту крипта крипты "
              "крипту крипте криптой монета монеты монету".split())

_lock = threading.Lock()
_prices: dict[tuple[str, str], tuple[float, float, float]] = {}  # (id, валюта) → (когда, цена, % за сутки)
_found: dict[str, str | None] = {}
_past_usd: dict[tuple[str, date], tuple[float, date] | None] = {}
CANDLES = "https://api.binance.com/api/v3/klines"
GECKO_DAYS = 360  # без ключа CoinGecko отдаёт историю за 365 дней
# Тикеры Binance; у монет, сменивших имя, — по порядку
_BINANCE = {"bitcoin": ["BTC"], "ethereum": ["ETH"], "solana": ["SOL"], "ripple": ["XRP"], "binancecoin": ["BNB"],
            "dogecoin": ["DOGE"], "the-open-network": ["TON"], "tron": ["TRX"], "usd-coin": ["USDC"],
            "litecoin": ["LTC"], "cardano": ["ADA"], "monero": ["XMR"], "polkadot": ["DOT"], "shiba-inu": ["SHIB"],
            "avalanche-2": ["AVAX"], "chainlink": ["LINK"], "stellar": ["XLM"], "bitcoin-cash": ["BCH"],
            "polygon-ecosystem-token": ["POL", "MATIC"], "pepe": ["PEPE"], "notcoin": ["NOT"],
            "hyperliquid": ["HYPE"], "near": ["NEAR"], "sui": ["SUI"], "zcash": ["ZEC"], "tether": []}


def find(text: str, when: str | None = None) -> dict | None:
    """Слоты намерения crypto, если вся фраза — вопрос о курсе знакомых монет."""
    t = normalize(text).replace("-", " ")
    ids = [_IDS[int(m.lastgroup[1:])] for m in _COIN_RE.finditer(t)]
    rest = _COIN_RE.sub(" ", t)
    cur = _CUR_RE.search(rest)
    rest = _CUR_RE.sub(" ", rest).split()
    if any(w not in _FILLER and not (when and w in fiat.PAST) for w in rest):
        return None
    if not ids:
        if not any(w.startswith("крипт") for w in rest) or {"монета", "монеты", "монету"} & set(rest):
            return None
        ids = ["bitcoin", "ethereum"]
    elif not rest and not cur and not when and "bitcoin" not in ids:
        return None  # одно слово «эфир» — ещё не вопрос о курсе
    return {"coins": list(dict.fromkeys(ids)), "currency": cur.lastgroup if cur else "usd", **({"date": when} if when else {})}


def _get(path: str, params: dict) -> dict:
    r = httpx.get(API + path, params=params, timeout=6)
    r.raise_for_status()
    return r.json()


def known(coin: str) -> str | None:
    """Id частой монеты по тикеру или английскому имени — без сети."""
    return _BY_TICKER.get(coin.strip().lower())


def resolve(coin: str) -> str | None:
    """Тикер или английское имя (от LLM) → id в CoinGecko. Тикеры не
    уникальны: из точных совпадений берётся монета с наибольшей капитализацией,
    монеты без места в рейтинге (подделки) не подходят."""
    key = coin.strip().lower()
    if key in _BY_TICKER:
        return _BY_TICKER[key]
    with _lock:
        if key in _found:
            return _found[key]
    hits = [c for c in _get("/search", {"query": key}).get("coins", [])
            if c.get("market_cap_rank") and key in (c["symbol"].lower(), c["name"].lower(), c["id"])]
    cid = min(hits, key=lambda c: c["market_cap_rank"])["id"] if hits else None
    with _lock:
        _found[key] = cid
    return cid


def prices(ids: list[str], cur: str) -> dict[str, tuple[float, float]]:
    """id → (цена, изменение за сутки в процентах)."""
    now = time.time()
    with _lock:
        have = {i: _prices[i, cur] for i in ids if (i, cur) in _prices}
    need = [i for i in ids if i not in have or now - have[i][0] > PRICE_TTL_S]
    if need:
        # Без ключа CoinGecko даёт всего несколько запросов в минуту, поэтому
        # сразу берутся все частые монеты во всех валютах
        try:
            j = _get("/simple/price", {"ids": ",".join(dict.fromkeys([*need, *COINS])),
                                       "vs_currencies": ",".join(CURRENCIES), "include_24hr_change": "true"})
            fresh = {(i, c): (now, float(v[c]), float(v.get(f"{c}_24h_change") or 0))
                     for i, v in j.items() for c in CURRENCIES if v.get(c)}
            with _lock:
                _prices.update(fresh)
            have.update({i: fresh[i, cur] for i in need if (i, cur) in fresh})
        except (httpx.HTTPError, ValueError):
            if any(i not in have or now - have[i][0] > STALE_S for i in need):
                raise
    return {i: v[1:] for i, v in have.items() if now - v[0] <= STALE_S}


def _candle(symbol: str, day: date, last: date) -> tuple[float, date] | None:
    """Цена закрытия дня; монеты ещё не было — первого дня торгов не позже last."""
    ms = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)
    r = httpx.get(CANDLES, params={"symbol": symbol + "USDT", "interval": "1d", "startTime": ms, "limit": 1}, timeout=6)
    if r.status_code == 400:  # нет такой пары
        return None
    r.raise_for_status()
    if not r.json():
        return None
    row = r.json()[0]
    at = datetime.fromtimestamp(row[0] / 1000, timezone.utc).date()
    return (float(row[4]), at) if at <= last else None


def past_usd(cid: str, symbols: list[str], day: date, last: date, today: date) -> tuple[float, date] | None:
    """Цена в долларах в этот день (или в первый день торгов не позже last)."""
    key = (cid, day)
    with _lock:
        if key in _past_usd:
            return _past_usd[key]
    hit, failed = None, None
    if today - day <= timedelta(days=GECKO_DAYS):
        try:
            j = _get(f"/coins/{cid}/history", {"date": day.strftime("%d-%m-%Y"), "localization": "false"})
            v = j.get("market_data", {}).get("current_price", {}).get("usd")
            hit = (float(v), day) if v else None
        except (httpx.HTTPError, ValueError) as e:  # лимит запросов — спросим Binance
            failed = e
    for s in symbols:
        hit = hit or _candle(s, day, last)
    if not hit and failed:
        raise failed
    if hit and hit[1] == day:
        with _lock:
            _past_usd[key] = hit
    return hit


def _past(slots: dict, ids: list[str], said: str | None, today: date) -> str:
    cur = slots.get("currency") if slots.get("currency") in CURRENCIES else "usd"
    parts = []
    for cid in ids:
        symbols = _BINANCE.get(cid) or ([slots["coin"].upper()] if slots.get("coin") and cid not in COINS else [])

        def value(day: date, last: date) -> tuple[float, date] | None:
            if day == today:
                got = prices([cid], cur).get(cid)
                return (got[0], day) if got else None
            hit = past_usd(cid, symbols, day, last, today)
            if not hit:
                return None
            v, at = hit
            if cur != "usd":
                t = fiat.archive(at)
                if "usd" not in t or cur not in t:
                    return None
                v *= t["usd"] / t[cur]
            return v, at

        def price(day: date, last: date) -> tuple[str, date] | None:
            hit = value(day, last)
            return (hit[0] and money(hit[0], cur).replace(" дают ", " давали " if day < today else " дают "), hit[1]) \
                if hit else None
        name = COINS[cid][0] if cid in COINS else said or "эта монета"
        her = name.endswith("а")
        if slots.get("change"):
            parts.append(dates.change_reply(name, "f" if her else "m", slots, today, value, lambda v: money(v, cur)))
            continue
        for when in filter(None, (slots["date"], slots.get("date_to"))):
            parts.append(dates.past_reply(name, "стоила" if her else "стоил", when, today, price))
    return dates.join(parts, slots["date"], today)


def money(v: float, cur: str) -> str:
    """Цена словами; у монет дешевле цента — сколько их дают за единицу валюты."""
    if v < 0.00995:
        n = round_sig(1 / v, 3)
        return f"за {CURRENCIES[cur]} дают примерно {with_unit(n, 'монету', 'монеты', 'монет', 'f', 'acc')}"
    return _money.money(v, cur)


def _percent(p: float) -> str:
    return with_unit(round(abs(p)), "процент", "процента", "процентов")


def _spoken(name: str | None) -> str | None:
    """Русское имя от LLM; латиницу синтезатор не прочтёт."""
    name = (name or "").strip().lower()
    return name if re.fullmatch(r"[а-яё][а-яё \-]*", name) else None


def reply(slots: dict, today: date | None = None) -> str:
    cur = slots.get("currency") if slots.get("currency") in CURRENCIES else "usd"
    said = _spoken(slots.get("name"))
    ids = slots.get("coins") or [resolve(slots.get("coin") or "")]
    if all(ids) and slots.get("date") and today and slots["date"] != today.isoformat():
        return _past(slots, ids, said, today)
    got = prices(ids, cur) if all(ids) else {}
    if not got:
        return f"Не нашла криптовалюту {said}." if said else "Не нашла такую криптовалюту."
    names = {i: COINS[i][0] if i in COINS else said or "эта монета" for i in got}
    if len(got) == 1:
        (cid, (price, change)), = got.items()
        value = money(price, cur)
        link = ":" if value.startswith("за ") else " сейчас"
        move = f"{'вырос' if change > 0 else 'упал'} на {_percent(change)}" if round(abs(change)) else "почти не изменился"
        text = f"{names[cid]}{link} {value}. За сутки курс {move}."
        return text[0].upper() + text[1:]
    parts = []
    for cid in ids:
        if cid in got:
            price, change = got[cid]
            move = f"{'плюс' if change > 0 else 'минус'} {_percent(change)}" if round(abs(change)) else "без изменений"
            parts.append(f"{names[cid][0].upper()}{names[cid][1:]}: {money(price, cur)}, за сутки {move}.")
    return " ".join(parts)
