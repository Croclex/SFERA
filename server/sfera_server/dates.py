"""Прошедшие даты во фразах: «пятнадцатого марта две тысячи десятого года»,
«вчера», «год назад», «в 2017 году» — и те же даты словами для ответа.

Дата — строка: "2010-03-15" (день), "2010-03" (месяц) или "2010" (год).
"""

import calendar
import re
from datetime import date, timedelta

from .numbers import HUNDRED_WORDS, TEN_WORDS, UNIT_WORDS, normalize

_MONTHS = ["январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр"]
_MONTH_RE = [re.compile(s + (r"(?:й|я|е|ю)" if s == "ма" else r"(?:ь|а|я|е|ю|у)?")) for s in _MONTHS]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]
_STEMS = {1: "перв", 2: "втор", 3: "треть", 4: "четвёрт", 5: "пят", 6: "шест", 7: "седьм", 8: "восьм", 9: "девят",
          10: "десят", 11: "одиннадцат", 12: "двенадцат", 13: "тринадцат", 14: "четырнадцат", 15: "пятнадцат",
          16: "шестнадцат", 17: "семнадцат", 18: "восемнадцат", 19: "девятнадцат", 20: "двадцат", 30: "тридцат",
          40: "сороков", 50: "пятидесят", 60: "шестидесят", 70: "семидесят", 80: "восьмидесят", 90: "девяност",
          2000: "двухтысячн"}
_ORDINALS = {s.replace("ё", "е") + e: n for n, s in _STEMS.items() for e in ("ого", "его", "ое", "е", "ом", "ем", "ый")}
_YEAR_WORD = {"год", "года", "году", "г"}


# --- Разбор ------------------------------------------------------------------------
def _number(toks: list[str], i: int) -> tuple[int, int, bool] | None:
    """Число с позиции i цифрами или словами, в том числе порядковое:
    (значение, позиция после него, порядковое ли)."""
    if i >= len(toks):
        return None
    m = re.fullmatch(r"(\d{1,4})(?:-?(го|е|й|м|ом|ого))?", toks[i])
    if m:
        return int(m.group(1)), i + 1, bool(m.group(2))
    total, limit, start = 0, 10_000, i
    while i < len(toks):
        t = toks[i]
        if t in _ORDINALS:
            n = _ORDINALS[t]
            if n >= limit or (10 <= n < 20 and limit <= 20):
                break
            return total + n, i + 1, True
        if t.startswith("тысяч") and limit == 10_000:
            total, limit = 1000, 1000
        elif t in HUNDRED_WORDS and limit > 100:
            total, limit = total + HUNDRED_WORDS[t], 100
        elif t in TEN_WORDS and limit > 20:
            total, limit = total + TEN_WORDS[t], 10
        elif t in UNIT_WORDS and UNIT_WORDS[t] and UNIT_WORDS[t] < limit:
            n = UNIT_WORDS[t]
            if n < 10 and limit == 10_000 and i + 1 < len(toks) and toks[i + 1].startswith("тысяч"):
                total, limit, i = n * 1000, 1000, i + 1
            else:
                return total + n, i + 1, False
        else:
            break
        i += 1
    return (total, i, False) if i > start else None


def _month(t: str) -> int | None:
    return next((n for n, rx in enumerate(_MONTH_RE, 1) if rx.fullmatch(t)), None)


def _year(toks: list[str], i: int, today: date) -> tuple[int, int] | None:
    """Год с позиции i: «2010 года», «две тысячи десятого», «десятого года»."""
    n = _number(toks, i)
    if not n:
        return None
    y, j, _ = n
    word = j < len(toks) and toks[j] in _YEAR_WORD
    if y < 100 and word:  # «в семнадцатом году», «девяносто восьмого года»
        y += 2000 if y <= today.year % 100 else 1900
    if not 1900 <= y <= 2100:
        return None
    return y, j + word


def _back(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def _at(toks: list[str], i: int, today: date) -> tuple[str, int] | None:
    """Дата, которая начинается ровно с токена i: (дата, позиция после неё)."""
    t = toks[i]
    days = {"вчера": 1, "позавчера": 2}.get(t)
    if days:
        return (today - timedelta(days=days)).isoformat(), i + 1
    # «на начало 2018 года», «в конце марта», «на конец года» — первый и последний день
    edge = re.fullmatch(r"(начал|кон)(?:о|е|а|ец|це|ца)", t)
    if edge and i + 1 < len(toks):
        if toks[i + 1] == "года":
            hit = str(today.year), i + 2
        else:
            y = None if _month(toks[i + 1]) else _year(toks, i + 1, today)
            hit = (str(y[0]), y[1]) if y else _at(toks, i + 1, today)
        if hit and len(hit[0]) < 10:
            return bounds(hit[0])[edge.group(1) == "кон"].isoformat(), hit[1]
        return None
    if t == "полгода" and toks[i + 1:i + 2] == ["назад"]:
        return _back(today, 6).isoformat(), i + 2
    if t in ("прошлом", "прошлого") and toks[i + 1:i + 2] in (["году"], ["года"]):
        return str(today.year - 1), i + 2
    if t == "прошлом" and toks[i + 1:i + 2] == ["месяце"]:
        return _back(today, 1).isoformat()[:7], i + 2
    n = _number(toks, i)
    # «неделю назад», «пять лет назад»
    cnt, j = (n[0], n[1]) if n else (1, i)
    if toks[j + 1:j + 2] == ["назад"] and cnt < 1000:
        unit = toks[j]
        if unit in ("день", "дня", "дней"):
            return (today - timedelta(days=cnt)).isoformat(), j + 2
        if unit.startswith("недел"):
            return (today - timedelta(weeks=cnt)).isoformat(), j + 2
        if unit.startswith("месяц"):
            return _back(today, cnt).isoformat(), j + 2
        if unit in ("год", "года", "лет"):
            return _back(today, 12 * cnt).isoformat(), j + 2
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", t)
    if m:
        return _iso(int(m.group(3)), int(m.group(2)), int(m.group(1)), i + 1)
    if n and 1 <= n[0] <= 31 and n[1] < len(toks) and _month(toks[n[1]]):
        mon, y = _month(toks[n[1]]), _year(toks, n[1] + 1, today)
        if y:
            return _iso(y[0], mon, n[0], y[1])
        # Без года — ближайшая прошедшая: 29 февраля ищем и в более старых годах
        for year in range(today.year, today.year - 8, -1):
            d = _iso(year, mon, n[0], n[1] + 1)
            if d and d[0] <= today.isoformat():
                return d
        return None
    mon = _month(t)
    if mon:
        y = _year(toks, i + 1, today)
        year, j = y or (today.year - (mon > today.month), i + 1)
        return f"{year}-{mon:02d}", j
    y = _year(toks, i, today)
    if y and (toks[y[1] - 1] in _YEAR_WORD or (i and toks[i - 1] == "в" and y[1] == len(toks))):
        return str(y[0]), y[1]
    return None


def _iso(y: int, m: int, d: int, j: int) -> tuple[str, int] | None:
    try:
        return date(y, m, d).isoformat(), j
    except ValueError:
        return None


def extract(text: str, today: date) -> tuple[str | None, str]:
    """Дата и фраза без неё. Даты нет — (None, фраза как была)."""
    keep = re.sub(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", r"\1q\2q\3", text)
    toks = [re.sub(r"^(\d+)q(\d+)q(\d+)$", r"\1.\2.\3", t) for t in normalize(keep).split()]
    for i in range(len(toks)):
        hit = _at(toks, i, today)
        if hit:
            start = i - (i > 0 and toks[i - 1] in ("в", "во", "на", "за", "от"))
            return hit[0], " ".join(toks[:start] + toks[hit[1]:])
    return None, text


def valid(s) -> str | None:
    """Дата от LLM, если это она."""
    try:
        date.fromisoformat({4: "{}-01-01", 7: "{}-01"}.get(len(s), "{}").format(s))
        return s if re.fullmatch(r"\d{4}(-\d\d){0,2}", s) else None
    except (TypeError, ValueError):
        return None


def bounds(s: str) -> tuple[date, date]:
    """Первый и последний день даты: у дня это он сам."""
    y, *rest = map(int, s.split("-"))
    if len(rest) == 2:
        d = date(y, *rest)
        return d, d
    if rest:
        return date(y, rest[0], 1), date(y, rest[0], calendar.monthrange(y, rest[0])[1])
    return date(y, 1, 1), date(y, 12, 31)


# --- Дата словами --------------------------------------------------------------------
def ordinal(n: int, prep: bool = False) -> str:
    """«пятнадцатого», «две тысячи десятого»; prep — «две тысячи десятом»."""
    from .numbers import words
    if n in _STEMS:
        return _STEMS[n] + ("ем" if prep else "его") if n == 3 else _STEMS[n] + ("ом" if prep else "ого")
    for size in (1000, 100, 10):
        if n > size and n % size:
            head = n - n % size
            return words(head) + " " + ordinal(n % size, prep)
    return words(n)


def _year_words(y: int, today: date, prep: bool = False) -> str:
    return f"{ordinal(y, prep)} {'году' if prep else 'года'}"


def day_words(d: date, today: date) -> str:
    """«пятнадцатого марта две тысячи десятого года»; год этого года не называется."""
    if (today - d).days in (1, 2):
        return "вчера" if (today - d).days == 1 else "позавчера"
    s = f"{ordinal(d.day)} {MONTHS_GEN[d.month - 1]}"
    return s if d.year == today.year else f"{s} {_year_words(d.year, today)}"


def when_words(s: str, today: date) -> str:
    """«вчера», «в марте две тысячи десятого года», «в две тысячи семнадцатом году»."""
    first, _ = bounds(s)
    if len(s) == 4:
        return "в " + _year_words(first.year, today, prep=True)
    if len(s) == 7:
        name = MONTHS_GEN[first.month - 1][:-1] + "е"
        return f"в {name}" + ("" if first.year == today.year else " " + _year_words(first.year, today))
    return day_words(first, today)


def join(parts: list[str], when: str, today: date) -> str:
    """Ответы о нескольких валютах: дата звучит один раз, в начале."""
    head = when_words(when, today)
    head = head[0].upper() + head[1:] + " "
    out = parts[:1]
    for p in parts[1:]:
        if p.startswith(head) and out[0].startswith(head):
            p = p[len(head)].upper() + p[len(head) + 1:]
        if p not in out:
            out.append(p)
    return " ".join(out)


def past_reply(name: str, stood: str, when: str, today: date, price) -> str:
    """Ответ о прошлой цене. price(день) → (сумма словами, день этой цены) или
    None. За месяц и год — цена в начале и в конце: одной за период нет."""
    first, last = bounds(when)
    head = when_words(when, today)
    cap = head[0].upper() + head[1:]
    if first > today:
        return "Будущих курсов я не знаю."
    if first == last:
        p = price(first, first)
        if not p:
            return f"{cap}: такого курса у меня нет."
        return f"{cap} {name}: {p[0]}." if p[0].startswith("за ") else f"{cap} {name} {stood} {p[0]}."
    a, b = price(first, min(last, today)), price(min(last, today), min(last, today))
    if not a or not b:
        return f"{cap}: такого курса у меня нет."
    word = "года" if len(when) == 4 else "месяца"
    start = f"в начале {word}" if a[1] == first else day_words(a[1], a[1])  # год уже назван
    end = f"в конце {word}" if last <= today else "сейчас"
    return f"{cap} {name}: {start} {a[0]}, {end} {b[0]}."
