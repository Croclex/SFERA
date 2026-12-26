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
_YEAR_WORD = {"год", "года", "году", "г", "годов", "годах", "годы"}
_EDGE = re.compile(r"(начал|кон)(?:о|е|а|у|ец|це|ца|цу)")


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
    edge = _EDGE.fullmatch(t)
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
    # «неделю назад», «пять лет назад»; «за неделю», «за последние три месяца»
    cnt, j = (n[0], n[1]) if n else (1, i)
    span = i > 0 and toks[i - 1] == "за"
    if span and t.startswith("последн") and i + 1 < len(toks):
        inner = _at(["за", *toks[i + 1:]], 1, today)
        return (inner[0], inner[1] + i) if inner else None
    if span and t == "полгода":
        return _back(today, 6).isoformat(), i + 1
    if span and t == "сутки":
        return (today - timedelta(days=1)).isoformat(), i + 1
    if j < len(toks) and cnt < 1000 and (toks[j + 1:j + 2] == ["назад"] or (span and not _year(toks, i, today))):
        unit, end = toks[j], j + 1 + (toks[j + 1:j + 2] == ["назад"])
        if unit in ("день", "дня", "дней"):
            return (today - timedelta(days=cnt)).isoformat(), end
        if unit.startswith("недел"):
            return (today - timedelta(weeks=cnt)).isoformat(), end
        if unit.startswith("месяц"):
            return _back(today, cnt).isoformat(), end
        if unit in ("год", "года", "лет"):
            return _back(today, 12 * cnt).isoformat(), end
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


_AND = ("и", "по", "до", "на")
SPAN = "период"  # предлог у «за неделю», «за последний год»: это срок, а не день
_PREP = ("в", "во", "на", "за", "от", "с", "со", "до", "по", "к")


def _spread(toks: list[str], today: date) -> list[str]:
    """Общее слово у двух дат — к каждой: «с 18 на 19 год» → «с 18 года на 19
    года», «на начало 2018 и 2019 годов», «с 1 по 15 марта 2020 года»."""
    for i in range(len(toks)):
        a = _number(toks, i)
        if not a or toks[a[1]:a[1] + 1] == [] or toks[a[1]] not in _AND:
            continue
        b = _number(toks, a[1] + 1)
        if not b or b[1] >= len(toks):
            continue
        left, mid, right = toks[:a[1]], toks[a[1]], toks[a[1] + 1:]
        if toks[b[1]] in _YEAR_WORD:
            edge = [toks[i - 1]] if i and _EDGE.fullmatch(toks[i - 1]) else []
            return left + ["года", mid] + edge + right
        if _month(toks[b[1]]) and a[0] <= 31 and b[0] <= 31:
            y = _year(toks, b[1] + 1, today)
            return left + toks[b[1]:y[1] if y else b[1] + 1] + [mid] + right
    return toks


def _bare_years(toks: list[str], years: bool) -> list[str]:
    """«В начале 19-го» → «в начале 19-го года». years — речь уже шла о годах:
    тогда и просто «а в 20-м?» — год, а не число месяца."""
    out, i = [], 0
    while i < len(toks):
        n = _number(toks, i)
        if not n:
            out.append(toks[i])
            i += 1
            continue
        out += toks[i:n[1]]
        after = toks[n[1]] if n[1] < len(toks) else ""
        edge = bool(out[:-(n[1] - i)]) and bool(_EDGE.fullmatch(out[-(n[1] - i) - 1]))
        if (edge or (years and n[2])) and 0 < n[0] < 100 and after not in _YEAR_WORD | {"числа"} and not _month(after) \
                and not (after in _AND and _number(toks, n[1] + 1)):
            out.append("года")
        i = n[1]
    return out


_INSTR = {"двумя": 2, "тремя": 3, "четырьмя": 4, "пятью": 5, "десятью": 10}
_UNIT = re.compile(r"(?P<d>д(?:ень|ня|ней|нем|нями))|(?P<w>недел\w+)|(?P<m>месяц\w*)|(?P<y>год|года|годом|годами|лет)")


def take_shift(text: str) -> tuple[tuple[str, int] | None, str]:
    """«Годом позже», «через два месяца», «неделей раньше» → (("y", 1), …) и
    фраза без этих слов; раньше — отрицательное число."""
    toks = normalize(text).split()
    for i in range(len(toks)):
        before = toks[i] in ("через", "спустя")
        j = i + before
        n = (_INSTR[toks[j]], j + 1) if j < len(toks) and toks[j] in _INSTR else _number(toks, j)
        cnt, k = (n[0], n[1]) if n else (1, j)
        m = _UNIT.fullmatch(toks[k]) if k < len(toks) else None
        after = toks[k + 1] if k + 1 < len(toks) else ""
        if not m or not cnt < 1000 or not (before or after in ("позже", "позднее", "спустя", "раньше")):
            continue
        end = k + 1 + (after in ("позже", "позднее", "спустя", "раньше"))
        return (m.lastgroup, -cnt if after == "раньше" else cnt), " ".join(toks[:i] + toks[end:])
    return None, text


def shift(d: str, by: tuple[str, int]) -> str:
    """Дата через срок by; год и месяц целиком остаются годом и месяцем."""
    unit, n = by
    first = bounds(d)[0]
    if unit in "dw":
        return (first + timedelta(days=n * (7 if unit == "w" else 1))).isoformat()
    out = _back(first, -n * (12 if unit == "y" else 1)).isoformat()
    return out[:len(d)] if unit == "y" or len(d) == 7 else out


def extract_all(text: str, today: date, years: bool = False) -> tuple[list[tuple[str, str]], str]:
    """Все даты с предлогом перед каждой и фраза без них. Дат нет — фраза как
    была. years — в разговоре уже шла речь о годах."""
    keep = re.sub(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", r"\1q\2q\3", text)
    toks = [re.sub(r"^(\d+)q(\d+)q(\d+)$", r"\1.\2.\3", t) for t in normalize(keep).split()]
    # Whisper пишет «на конец года» как «наконец года»
    toks = [w for i, t in enumerate(toks)
            for w in (("на", "конец") if t == "наконец" and i + 1 < len(toks)
                      and (toks[i + 1] in _YEAR_WORD or toks[i + 1].isdigit() or _month(toks[i + 1])) else (t,))]
    # «в 2018 году, на начало года» → «на начало 2018 года»
    joined = re.sub(r"\b(?:в )?(\d{4}) (?:году|года|год) (?:на |в )?(начал[оеа]|конец|конце)(?: года)?(?= |$)", r"на \2 \1 года",
                    " ".join(toks))
    toks = _spread(_bare_years(joined.split(), years), today)
    out, rest, yearless, i = [], [], None, 0
    while i < len(toks):
        hit = _at(toks, i, today)
        if not hit:
            rest.append(toks[i])
            i += 1
            continue
        prep = rest.pop() if rest and rest[-1] in _PREP else ""
        d, j = hit
        if prep == "за" and len(d) == 10 and not any(_month(t) or "." in t for t in toks[i:j]):
            prep = SPAN
        # «с 1 января по 1 июня 2020 года»: год назван один раз, но относится к обеим
        bare = bool(_month(toks[j - 1]))
        if yearless is not None and not bare and len(d) == 10 and any(_month(t) for t in toks[i:j]):
            old = out[yearless][0]
            fixed = _iso(int(d[:4]), int(old[5:7]), int(old[8:10] or 1), 0)
            if fixed:
                out[yearless] = (fixed[0][:len(old)], out[yearless][1])
        yearless = len(out) if bare else None
        out.append((d, prep))
        i = j
    return (out, " ".join(rest)) if out else ([], text)


def extract(text: str, today: date) -> tuple[str | None, str]:
    """Первая дата и фраза без дат. Даты нет — (None, фраза как была)."""
    found, rest = extract_all(text, today)
    return (found[0][0] if found else None), rest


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


def _shift(p: float, kind: str) -> str:
    """«подешевел на семьдесят два процента», «подорожал в четыре раза»; kind — m, f, pl."""
    from .numbers import plural, with_unit, words
    tail = {"m": "", "f": "а", "pl": "и"}[kind]
    if abs(p) < 0.05:
        return "в цене почти не " + {"m": "изменился", "f": "изменилась", "pl": "изменились"}[kind]
    verb = ("подорожал" if p > 0 else "подешевел") + tail
    if p >= 200:
        return f"{verb} примерно в {with_unit(round(p / 100 + 1), 'раз', 'раза', 'раз')}"
    whole, tenth = divmod(round(abs(p) * 10), 10)
    if whole >= 10 or not tenth:
        return f"{verb} на {with_unit(round(abs(p)), 'процент', 'процента', 'процентов')}"
    return (f"{verb} на {words(whole, 'f', 'acc') if whole != 0 else 'ноль'} {'целую' if whole == 1 else 'целых'} "
            f"{words(tenth, 'f', 'acc')} {plural(tenth, 'десятую', 'десятых', 'десятых')} процента")


def change_reply(name: str, kind: str, slots: dict, today: date, value, say) -> str:
    """Изменение между slots["date"] и slots["date_to"] (None — сейчас).
    value(день, крайний день) → (число, день этой цены) или None; say(число) — словами."""
    a = date.fromisoformat(slots["date"])
    b = date.fromisoformat(slots["date_to"]) if slots.get("date_to") else today
    if a > today or b > today:
        return "Будущих курсов я не знаю."

    def label(d: date) -> str:
        return "сейчас" if d == today else day_words(d, today)
    ends = []
    for day, last in ((a, b), (b, b)):
        v = value(day, last)
        if not v:
            head = label(day)
            return f"{head[0].upper()}{head[1:]}: такого курса у меня нет."
        ends.append(v)
    (v1, d1), (v2, d2) = ends
    if d1 == d2:  # торги начались только в последний день
        return f"{label(a)[0].upper()}{label(a)[1:]}: такого курса у меня нет."
    text = f"{name} {_shift((v2 / v1 - 1) * 100, kind)}: {label(d1)} — {say(v1)}, {label(d2)} — {say(v2)}."
    return text[0].upper() + text[1:]
