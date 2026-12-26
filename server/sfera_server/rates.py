"""Вопросы о курсах целиком: сейчас, на дату, на две даты и «насколько
изменился». Что спрашивают, узнают crypto.find и fiat.find, даты — dates.

Короткое продолжение («а как изменилась цена?», «а на начало 2019 года?»)
понимается по прошлым вопросам о курсе (quotes). Проценты считает код по
ценам из архивов, а не LLM.
"""

import re
from datetime import date, timedelta

from . import crypto, dates, fiat
from .numbers import normalize

INTENTS = ("crypto", "fiat")
_CHANGE = re.compile(r"измени\w*|выросл?[аио]?|упал[аио]?|подорожал[аио]?|подешевел[аио]?|снизил\w*|повысил\w*|просел[аио]?|"
                     r"разниц\w|процент\w*")
# Слова, по которым продолжение о курсе узнаётся и после посторонней темы
_PRICE = re.compile(r"цен[аыу]|стоимость|курс\w*|стоил[аио]?|стоял[ао]?|стоит|подорожал\w*|подешевел\w*|процент\w*")
# Слова вокруг вопроса о прошлом и об изменении — сверх тех, что знают find()
_AROUND = set("курса курсов насколько сильно с со до по от между он она оно его ее они стал стала стало стоить раз посмотри "
              "посчитай соотношении последний последнюю последние последнее было точно цифрах еще потом затем напомни о этого".split())
_ASSET = ("coins", "coin", "name", "currency", "from", "to", "amount")


def asset(slots: dict) -> dict:
    """О чём вопрос, без дат: для сравнения с прошлым вопросом."""
    return {k: v for k, v in slots.items() if k in _ASSET}


def _about(slots: dict) -> tuple:
    what = slots.get("coins") or slots.get("from") or [str(slots.get("coin")).lower()]
    return tuple(what), slots.get("to") or slots.get("currency") or "rub"


def _first(d: str | None) -> str | None:
    return dates.bounds(d)[0].isoformat() if d else None


def change(a: str, b: str | None, today: date) -> dict:
    """Слоты сравнения: даты по порядку, date_to=None — сейчас."""
    a, b = _first(a), (dates.bounds(b)[1].isoformat() if len(b) == 7 else _first(b)) if b else None
    if b and a > b:
        a, b = b, a
    if b and b >= today.isoformat() > a:
        b = None
    return {"date": a, "date_to": b, "change": True}


def _whole(d: str, today: date) -> dict:
    """Изменение за месяц или год — от первого дня до последнего."""
    a, b = dates.bounds(d)
    return change(a.isoformat(), b.isoformat(), today)


def _change_of(found: list[tuple[str, str]], past: list[dict], today: date) -> dict | None:
    if len(found) == 2:
        return change(found[0][0], found[1][0], today)
    seen = [s.get("date") for s in past]
    if found:
        d, prep = found[0]
        if prep in ("с", "со", "от"):
            return change(d, None, today)
        if len(d) < 10:
            return _whole(d, today)
        # «а сколько он стоил 1 января 2019 года и как изменилась цена» —
        # сравнить с датой прошлого вопроса, если она была
        before = next((s for s in reversed(seen) if s and _first(s) != d), None) if prep != dates.SPAN else None
        return change(d, before, today)
    if past and (past[-1].get("change") or past[-1].get("date_to")):
        return change(past[-1]["date"], past[-1].get("date_to"), today)
    if len(seen) > 1 and seen[-1] != seen[-2]:
        a, b = seen[-2:]
        return change(a or b, b if a else None, today)
    if seen and seen[-1]:
        return change(seen[-1], None, today) if len(seen[-1]) == 10 else _whole(seen[-1], today)
    return change((today - timedelta(days=1)).isoformat(), None, today)


def _shifted(by: tuple[str, int], last: dict, changed: bool, today: date) -> dict | None:
    """«А годом позже?» — от даты прошлого вопроса; после сравнения —
    следующее (или предыдущее) сравнение: 2018→2019, потом 2019→2020."""
    now = today.isoformat()
    if last.get("change") and by[1] < 0:
        base = last["date"]
    else:
        base = last.get("date_to") or (now if last.get("change") else last.get("date")) or now
    try:
        to = dates.shift(base, by)
    except (ValueError, OverflowError):
        return None
    if not (last.get("change") or changed):
        return {"date": to}
    a, b = sorted((_first(base), _first(to)))
    # Будущую дату не подменяем сегодняшней: ответ — «будущих курсов не знаю»
    return change(a, b, today) if b <= now else {"date": to}


def find(text: str, today: date, quotes: list[tuple[str, dict]] = (), aside: bool = False) -> tuple[str, dict] | None:
    """(намерение, слоты), если вся фраза — вопрос о курсе. quotes — прошлые
    вопросы о курсе в этом разговоре, от старых к новым. aside — после них был
    свободный вопрос: тогда продолжение узнаётся только по словам о цене."""
    text = fiat.spell_signs(text)
    by, cut = dates.take_shift(text) if quotes else (None, text)
    if by:
        text = cut
    years = any((s.get("date") or "").endswith("-01-01") or (s.get("date_to") or "").endswith("-12-31")
                or len(s.get("date") or "") == 4 for _, s in quotes[-1:])
    found, rest = dates.extract_all(text, today, years)
    # Whisper: «как изменилась цена» → «как изменил сцена»
    toks = ["цена" if t == "сцена" else t for t in normalize(rest).split()]
    changed = any(_CHANGE.fullmatch(t) for t in toks)
    # «курс доллара за неделю» — тоже об изменении
    changed = changed or any(p == dates.SPAN for _, p in found)
    if len(found) > 2 or (by and found):
        return None
    if found or changed or by:
        rest = " ".join(t for t in toks if not _CHANGE.fullmatch(t) and t not in _AROUND)
    when = found[0][0] if found else "?" if changed or by else None
    hit = None
    for intent, f in (("crypto", crypto.find), ("fiat", fiat.find)):
        slots = f(rest, when)
        if slots:
            hit = intent, asset(slots)
            break
    if not hit:
        if not quotes or not (found or changed or by) or (aside and not any(_PRICE.fullmatch(t) for t in toks)):
            return None
        if any(t not in crypto._FILLER | fiat._FILLER | fiat.PAST for t in rest.split()):
            return None
        hit = quotes[-1][0], asset(quotes[-1][1])
    intent, slots = hit
    if by:
        moved = _shifted(by, quotes[-1][1], changed, today)
        return (intent, {**slots, **moved}) if moved else None
    if changed:
        past = [s for i, s in quotes if i == intent and _about(s) == _about(slots)]
        slots.pop("amount", None)
        return intent, {**slots, **({"amount": None} if intent == "fiat" else {}), **_change_of(found, past, today)}
    if found:
        slots["date"] = found[0][0]
        if len(found) == 2 and found[1][0] != found[0][0]:
            slots["date_to"] = found[1][0]
    return intent, slots
