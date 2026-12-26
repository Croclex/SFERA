"""Курсы обычных валют и перевод сумм: «курс доллара», «сто долларов в рублях».

Источник — официальный курс ЦБ РФ (зеркало cbr-xml-daily.ru: JSON без ключа
и со вчерашним курсом, все валюты к рублю); остальные пары считаются через
рубль. Запасной — open.er-api.com. Валюта ответа по умолчанию — рубль.
Курс на прошлую дату — архив cbr.ru (с 1992 года), лари до его появления в
архиве — у Нацбанка Грузии.
"""

import re
import threading
import time
from datetime import date
from xml.etree import ElementTree

import httpx

from . import dates
from .money import CURRENCIES, money, units
from .numbers import plural, tokens_with_numbers, words

CBR_URL = "https://www.cbr-xml-daily.ru/daily_json.js"
ARCHIVE_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
GEL_URL = "https://nbg.gov.ge/gw/api/ct/monetarypolicy/currencies/en/json/"
SPARE_URL = "https://open.er-api.com/v6/latest/USD"
TTL_S = 3600
STALE_S = 3 * 86400  # банк не ответил — годится курс последних дней

# Как валюту называют вслух и как это пишет Whisper («в Ларе», «турецкой виры»);
# фраза уже без «ё» и в нижнем регистре
_NAMES = {
    "cad": r"канадск\w+ доллар\w*",
    "aud": r"австралийск\w+ доллар\w*",
    "byn": r"белорусск\w+ рубл\w+",
    "usd": r"(?:американск\w+ )?(?:доллар(?:а|у|ом|е|ы|ов|ам|ах)?|бакс(?:а|у|е|ы|ов|ам|ах)?)(?: сша)?",
    "eur": r"евро",
    "rub": r"(?:российск\w+ )?рубл(?:ь|я|яр|ю|е|ем|и|ей|ям|ях)",
    "gel": r"(?:грузинск\w+ )?ларр?(?:и|е|ий)",
    "uah": r"(?:украинск\w+ )?грив(?:на|ны|ну|не|ен|нам|нах)",
    "try": r"турецк\w+ [лв]ир\w*|лир(?:а|ы|у|е|ой|ам|ах)?",
    "gbp": r"(?:английск\w+ |британск\w+ )?фунт(?:а|у|е|ы|ов|ам|ах)?(?: стерлингов)?",
    "cny": r"(?:китайск\w+ )?юан(?:ь|я|ю|е|и|ей|ям|ях)",
    "kzt": r"(?:казахстанск\w+ |казахск\w+ )?те[нг]ге",
    "amd": r"(?:армянск\w+ )?драм(?:а|у|е|ы|ов|ам|ах)?",
    "azn": r"(?:азербайджанск\w+ )?манат(?:а|у|е|ы|ов|ам|ах)?",
    "ils": r"(?:израильск\w+ )?шекел(?:ь|я|ю|е|и|ей|ям|ях)",
    "pln": r"(?:польск\w+ )?злот(?:ый|ого|ому|ом|ые|ых|ым)",
    "chf": r"(?:швейцарск\w+ )?франк(?:а|у|е|и|ов|ам|ах)?",
    "aed": r"дирхам(?:а|у|е|ы|ов|ам|ах)?",
    "jpy": r"(?:японск\w+ )?иен(?:а|ы|у|е|ам|ах)?",
}
_RE = re.compile(r"\b(?:" + "|".join(f"(?P<{c}>{rx})" for c, rx in _NAMES.items()) + r")\b")
_SIGNS = {"$": " долларов ", "€": " евро ", "₽": " рублей ", "₾": " лари "}

# Кроме валют и чисел во фразе могут быть только эти слова: «почему упал
# рубль», «курс доллара в 2010 году» — вопросы для LLM
_ASK = set("курс курсы сколько почем чем цена цену стоимость стоит стоят переведи перевести конвертируй а как".split())
_FILLER = _ASK | set("какой какая каков сейчас сегодня текущий у на за и ну что с в к по там дела это будет равен равна "
                     "равно скажи подскажи назови узнай мне пожалуйста сфера валют валюты валюта обмена отношению дают "
                     "дадут".split())

# С датой — ещё и вопросы о прошлом: «сколько стоил доллар год назад»
PAST = set("был была было были стоил стоила стоило стоили стоял стояла".split())

_lock = threading.Lock()
_archive: dict[date, dict[str, float]] = {}  # день → рублей за единицу
_rates: tuple[float, dict[str, tuple[float, float]]] | None = None  # когда, код → (рублей за 1, вчера)


def _amount(run: list) -> int | None:
    """[2, "тысячи", 500] → 2500, ["тысяча"] → 1000; непонятное → None."""
    total, cur = 0, None
    for t in run:
        if isinstance(t, int):
            if cur is not None:
                return None
            cur = t
        else:
            total += (1 if cur is None else cur) * (1000 if t.startswith("тысяч") else 1_000_000)
            cur = None
    return total + (cur or 0)


def _is_number(t) -> bool:
    return isinstance(t, int) or bool(re.fullmatch(r"тысяч\w?|миллион(?:а|ов)?", t))


def spell_signs(text: str) -> str:
    """«$100», «100$» → «100 долларов»."""
    for sign, word in _SIGNS.items():
        text = re.sub(rf"{re.escape(sign)}\s*(\d[\d ]*)", rf"\1{word}", text).replace(sign, word)
    return text


def find(text: str, when: str | None = None) -> dict | None:
    """Слоты намерения fiat, если вся фраза — вопрос о курсе или перевод суммы.
    when — дата, уже вынутая из фразы (dates.extract)."""
    text = spell_signs(text)
    past = {"date": when} if when else {}
    text = re.sub(r"(?<=\d)[ \u00a0](?=\d{3}\b)", "", text)  # «1 000» → «1000»
    if re.search(r"\d[.,]\d", text):
        return None  # дробные суммы разберёт LLM
    low = re.sub(r"[-\s]+", " ", text.lower().replace("ё", "е"))
    toks = tokens_with_numbers(_RE.sub(lambda m: f" cur{m.lastgroup} ", low))
    at = [i for i, t in enumerate(toks) if isinstance(t, str) and re.fullmatch(r"cur[a-z]{3}", t)]
    nums = [i for i, t in enumerate(toks) if _is_number(t)]
    rest = [t for i, t in enumerate(toks) if i not in at and i not in nums]
    if any(t not in _FILLER and not (when and t in PAST) for t in rest) or ("курс" in rest and "будет" in rest):
        return None
    if not at:
        ok = not nums and {"валют", "валюты"} & set(rest) and {"курс", "курсы"} & set(rest)
        return {"from": ["usd", "eur"], "to": None, "amount": None, **past} if ok else None
    if not (when or _ASK & set(rest) or (nums and len(at) > 1)):
        return None  # просто «доллар» или «сто рублей»
    codes = [toks[i][3:] for i in at]
    amount = None
    if nums:
        # Число — одно и прямо перед валютой: «сто долларов»
        if nums != list(range(nums[0], nums[-1] + 1)) or nums[-1] + 1 not in at:
            return None
        amount = _amount(toks[nums[0]:nums[-1] + 1])
        if not amount:
            return None
        owner = at.index(nums[-1] + 1)
    to = None
    if len(codes) > 1:
        between = toks[at[-2] + 1:at[-1]]
        if at[0] and toks[at[0] - 1] == "сколько" or (nums and owner == len(at) - 1):
            to = codes.pop(0)  # «сколько рублей в долларе»
        elif (toks[at[-1] - 1] in ("в", "к", "на") or not between) and "и" not in between:
            to = codes.pop()  # «доллар к рублю», «евро доллар»
    if amount and len(codes) != 1:
        return None
    return {"from": list(dict.fromkeys(codes)), "to": to, "amount": amount if amount != 1 else None, **past}


def _load() -> dict[str, tuple[float, float]]:
    try:
        r = httpx.get(CBR_URL, timeout=5, follow_redirects=True)
        r.raise_for_status()
        out = {c.lower(): (v["Value"] / v["Nominal"], v["Previous"] / v["Nominal"])
               for c, v in r.json()["Valute"].items()}
        out["usd"]  # без доллара ответ негодный
        return {**out, "rub": (1.0, 1.0)}
    except (httpx.HTTPError, ValueError, LookupError, TypeError, AttributeError, ZeroDivisionError) as e:
        print(f"[SFERA] курс ЦБ РФ: {e} — беру запасной", flush=True)
    return _spare()


def _spare() -> dict[str, tuple[float, float]]:
    r = httpx.get(SPARE_URL, timeout=5)
    r.raise_for_status()
    j = r.json()["rates"]
    return {c.lower(): (j["RUB"] / v,) * 2 for c, v in j.items() if v}


def rates() -> dict[str, tuple[float, float]]:
    global _rates
    with _lock:
        now = time.time()
        if _rates and now - _rates[0] < TTL_S:
            return _rates[1]
        try:
            _rates = (now, _load())
        except (httpx.HTTPError, ValueError, LookupError):
            if not _rates or now - _rates[0] > STALE_S:
                raise
        return _rates[1]


def archive(day: date) -> dict[str, float]:
    """Рублей за единицу валюты в этот день (в выходные — последний курс)."""
    with _lock:
        if day in _archive:
            return _archive[day]
    r = httpx.get(ARCHIVE_URL, params={"date_req": day.strftime("%d/%m/%Y")}, timeout=6, follow_redirects=True)
    r.raise_for_status()
    out = {}
    for v in ElementTree.fromstring(r.content).iter("Valute"):
        value, nominal = (float(v.findtext(k).replace(",", ".")) for k in ("Value", "Nominal"))
        out[v.findtext("CharCode").lower()] = value / nominal
    if out:
        out["rub"] = 1.0
        if "gel" not in out and "usd" in out:
            try:
                g = httpx.get(GEL_URL, params={"date": day.isoformat()}, timeout=6)
                g.raise_for_status()
                usd = next(c for c in g.json()[0]["currencies"] if c["code"] == "USD")
                out["gel"] = out["usd"] / (usd["rate"] / usd["quantity"])
            except (httpx.HTTPError, ValueError, LookupError, TypeError, StopIteration, ZeroDivisionError) as e:
                print(f"[SFERA] курс лари на {day}: {e}", flush=True)
                return out  # без лари не запоминаем: вдруг в следующий раз ответит
    with _lock:
        _archive[day] = out
    return out


def _target(src: str, to: str | None) -> str:
    to = to or "rub"
    if to == src:
        to = "eur" if src == "usd" else "usd"
    return to


def _one(src: str, to: str, amount: float | None, table: dict) -> str:
    price = table[src][0] / table[to][0]
    if amount:
        return f"{_said(amount, src)} — это {money(amount * price, to, 4)}"
    n = 1
    while price * n < (0.1 if n == 1 else 1):  # «сто рублей — это доллар двадцать», а не доли цента
        n *= 10
    if n > 1:
        return f"{units(n, src)} — это {money(n * price, to, 4)}"
    return f"{CURRENCIES[src][0][0]} сейчас {money(price, to, 4)}"


def _past(slots: dict, today: date) -> str:
    srcs = [c for c in slots.get("from") or [] if c in CURRENCIES]
    if not srcs or (slots.get("to") and slots["to"] not in CURRENCIES):
        return "Курс этой валюты я не знаю."
    parts = []
    for src in srcs:
        dst = _target(src, slots.get("to"))
        n = slots.get("amount")

        def value(day: date) -> float | None:
            t = archive(day)
            return t[src] / t[dst] if src in t and dst in t else None
        first, last = dates.bounds(slots["date"])
        fem = CURRENCIES[src][1] == "f"
        if slots.get("change"):
            v = value(min(last, today))
            k = 1
            while v and v * k < (0.1 if k == 1 else 1):
                k *= 10
            parts.append(dates.change_reply(
                units(k, src) if k > 1 else CURRENCIES[src][0][0], "pl" if k > 1 else "f" if fem else "m", slots, today,
                lambda day, _last: (value(day), day) if value(day) else None, lambda v: money(v * k, dst, 4)))
            continue
        if not n and first <= today:  # «сто рублей», если один — доли цента
            v = value(min(last, today))
            while v and v * (n or 1) < (1 if n else 0.1):
                n = (n or 1) * 10

        def price(day: date, _last: date) -> tuple[str, date] | None:
            v = value(day)
            return (money(v * (n or 1), dst, 4), day) if v else None
        name = _said(n, src) if n else CURRENCIES[src][0][0]
        stood = "стоили" if n else "стоила" if fem else "стоил"
        for when in filter(None, (slots["date"], slots.get("date_to"))):
            parts.append(dates.past_reply(name, stood, when, today, price))
    return dates.join(parts, slots["date"], today)


def _said(amount: float, src: str) -> str:
    n = int(amount)
    if n == amount:
        return units(n, src)
    return (f"{words(n, 'f')} {plural(n, 'целая', 'целых', 'целых')} "
            f"{words(round((amount - n) * 10), 'f')} десятых {CURRENCIES[src][0][1]}")


def reply(slots: dict, today: date | None = None) -> str:
    if slots.get("date") and today and slots["date"] != today.isoformat():
        return _past(slots, today)
    table = rates()
    to = slots.get("to")
    if any(c in CURRENCIES and c not in table for c in [*(slots.get("from") or []), to]):
        table = {**_spare(), **table}  # шекеля у ЦБ нет
    srcs = [c for c in slots.get("from") or [] if c in CURRENCIES and c in table]
    if not srcs or (to and (to not in CURRENCIES or to not in table)):
        return "Курс этой валюты я не знаю."
    parts = []
    for src in srcs:
        dst = _target(src, to)
        s = _one(src, dst, slots.get("amount"), table)
        parts.append(s[0].upper() + s[1:] + ".")
    if len(srcs) == 1 and not slots.get("amount"):
        # Дневное изменение у валют обычно доли процента — говорим только о заметном
        change = (table[srcs[0]][0] / table[dst][0]) / (table[srcs[0]][1] / table[dst][1]) * 100 - 100
        p = int(abs(change) + 0.5)
        if p:
            parts.append(f"За день курс {'вырос' if change > 0 else 'упал'} на {words(p)} "
                         f"{plural(p, 'процент', 'процента', 'процентов')}.")
    return " ".join(parts)
