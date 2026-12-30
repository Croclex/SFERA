"""Ответы на уточняющие вопросы колонки: «Когда напомнить?» — «через пять
минут», «О чём напомнить?» — «выключить плиту».

Вопрос (pending) — намерение, уже известные слоты и чего не хватает. Плата
получает напоминание или будильник, только когда известно всё: заменить уже
поставленное она не умеет.
"""

import re
from datetime import datetime

from . import rules
from .numbers import ORDINAL_GEN, tokens_with_numbers
from .rules import Parsed

_CANCEL = set("отмена отмени отменить не надо нужно нет ничего передумал передумала забудь уже спасибо ладно хорошо ок окей ой тогда пожалуй я мне больше "
              "ну а все давай напоминание напоминать будильник таймер ставь".split())
_CANCEL_KEYS = {"отмена", "отмени", "отменить", "нет", "не", "передумал", "передумала", "забудь"}
_NOISE = set("да ага угу кхм хм эм ну э а и сейчас так".split())
_MUMBLE = re.compile(r"[мэ]+|[хг]м+|мгм|а{2,}|у{2,}|э+м+")  # «Ммм», «Эээ»
_NO_TEXT = set("просто так ни о чем неважно не важно без текста все равно напомни напомнить ничего".split())
_ASKING = set("кто какой какая какое какие сколько почему зачем когда где куда откуда как чей".split())
_TIME = (rules.HOUR_UNIT | rules.MIN_UNIT | rules.SEC_UNIT | rules.DAYPART | set(ORDINAL_GEN) |
         set("в во на к через без четверти четверть пол половина половину половине полдень полночь полчаса полминуты "
             "полтора полторы половиной половинкой минутку с и : ровно сегодня завтра послезавтра ну давай пожалуйста "
             "поставь меня разбуди время это примерно хочу мне надо".split()))


_HINTS = {
    "time": "Когда напомнить? Через две минуты. Через пять минут. Через час. В семь вечера. Завтра в девять утра. Отмена.",
    "duration": "На сколько поставить таймер? На две минуты. Пять минут. Полчаса. На час. Отмена.",
}


def hint(pending: dict | None) -> str:
    """Подсказка Whisper для ответа на вопрос; пусто — обычная."""
    return _HINTS.get(pending["ask"], "") if pending else ""


def missing(p: Parsed) -> dict | None:
    """Чего не хватает для команды — или None, если уточнять нечего."""
    if p.intent == "reminder_set" and not p.slots.get("text"):
        return {"intent": p.intent, "ask": "text", "slots": dict(p.slots)}
    reason = p.slots.get("reason", "") if p.intent == "none" else ""
    if reason in ("alarm_set_no_time", "reminder_set_no_time"):
        return {"intent": reason.removesuffix("_no_time"), "ask": "time", "slots": {"text": p.slots.get("text", "")}}
    if reason == "timer_no_duration":
        return {"intent": "timer_set", "ask": "duration", "slots": {}}
    return None


def _again(pending: dict) -> Parsed:
    if pending["ask"] == "text":
        return Parsed("reminder_set", dict(pending["slots"], text=""))
    if pending["ask"] == "duration":
        return Parsed("none", {"reason": "timer_no_duration"})
    return Parsed("none", {"reason": pending["intent"] + "_no_time", "text": pending["slots"].get("text", "")})


def _infinitive(t) -> bool:
    return isinstance(t, str) and bool(re.fullmatch(r"\w{2,}(?:ть|ти|чь)(?:ся|сь)?", t))


def _reminder(slots: dict, now: datetime) -> Parsed:
    """Пока уточняли, время могло пройти — тогда плата поставила бы на завтра.
    Напомнить сразу, как колонка договорит."""
    at = (slots["hour"], slots["minute"], slots.get("second", 0))
    if slots["day"] == "today" and at <= (now.hour, now.minute, now.second):
        slots = {"text": slots.get("text", ""), **rules.in_seconds(10, now)}
    return Parsed("reminder_set", slots)


def _fix_in(toks: list) -> list:
    """«Через» в начале ответа Whisper часто портит: «Без две минуты»,
    «Тбилис две минуты», «В пять минут», «Без час». После него — только срок,
    поэтому первое слово ничего другого значить не может."""
    if len(toks) < 2 or not isinstance(toks[0], str) or toks[0] == "через" or toks[0] in rules.DAY_WORDS:
        return toks
    rest = toks[1:]
    minutes = len(rest) == 2 and isinstance(rest[0], int) and isinstance(rest[1], str) and \
        rest[1].startswith(("минут", "секунд"))
    hour = len(rest) == 1 and rest[0] in ("час", "часа", "полчаса") and (toks[0] == "без" or toks[0] not in _TIME)
    if hour:
        rest = ["час" if rest[0] == "часа" else rest[0]]
    return ["через", *rest] if minutes or hour else toks


def _time(toks: list, intent: str, now: datetime) -> Parsed | None:
    """«Через пять минут», «в семь вечера», «семь тридцать», «пять минут»."""
    if "через" not in toks and rules._has(toks, "минут", "секунд", "полчаса") and "в" not in toks and "без" not in toks \
            and not any(t in rules.HOUR_UNIT for t in toks):
        toks = ["через", *toks]
    for variant in (toks, ["в", *toks], [x for t in toks for x in ((t, "в") if t in rules.DAY_WORDS else (t,))]):
        p = rules._timed(intent, variant, now)
        if p.intent == intent:
            return p
    return None


def adopt(pending: dict, parsed: Parsed, text: str, now: datetime) -> Parsed:
    """Ответ на «Когда напомнить?» с ослышкой поняла только LLM — и, не зная
    вопроса, сделала таймер или будильник. Ставим то, о чём шла речь."""
    want = pending["intent"]
    if pending["ask"] != "time" or parsed.intent == want or rules._has(tokens_with_numbers(text), "таймер", "будильник", "напомн", "напомин"):
        return parsed
    s = parsed.slots
    if parsed.intent == "timer_set" and s.get("seconds"):
        slots = rules.in_seconds(s["seconds"], now)
    elif parsed.intent in ("alarm_set", "reminder_set") and "hour" in s:
        slots = {k: s[k] for k in ("hour", "minute", "day") if k in s}
    else:
        return parsed
    if not slots.get("day"):
        return parsed
    if want == "reminder_set":
        slots["text"] = pending["slots"].get("text", "")
    return Parsed(want, slots)


def answer(pending: dict, text: str, now: datetime) -> Parsed | None:
    """Команда целиком, повтор вопроса или отмена; None — это не ответ, а
    новая фраза, её разбирают как обычно."""
    toks = tokens_with_numbers(text)
    if not toks:
        return None
    ask, slots = pending["ask"], pending["slots"]
    if ask == "text" and all(t in _NO_TEXT for t in toks) and not any(t in _CANCEL_KEYS for t in toks):
        return _reminder({**slots, "text": "напоминание"}, now)
    if all(t in _CANCEL for t in toks) and any(t in _CANCEL_KEYS for t in toks):
        return Parsed("cancelled")
    toks = [t for t in toks if not (isinstance(t, str) and _MUMBLE.fullmatch(t))]
    if all(t in _NOISE for t in toks):  # и «ммм»: спросить ещё раз
        return _again(pending)
    command = rules.parse(text, now)
    if ask == "text":
        # «Проверить погоду», «выключить радио» — о чём напомнить, а «выключи
        # радио» — уже новая команда
        if command and (command.intent == "bye" or not _infinitive(toks[0])):
            return None
        if toks[0] in _ASKING or toks[:2] == ["что", "такое"]:
            return None
        while toks and toks[0] in ("о", "об", "про", "что", "чтобы", "напомни", "мне", "ну", "том", "надо", "нужно"):
            toks = toks[1:]
        note = " ".join(str(t) for t in toks)
        return _reminder({**slots, "text": note}, now) if note else _again(pending)
    if command and command.intent != "none":
        return None
    if ask == "duration":
        if any(isinstance(t, str) and t not in _TIME for t in toks):
            return None
        d = rules.find_duration(toks)
        numbers = [t for t in toks if isinstance(t, int)]
        if not d and len(numbers) == 1 and numbers[0] > 0:  # «на сколько?» — «пять»
            d = numbers[0] * 60, 0, 0
        return Parsed("timer_set", {"seconds": d[0]}) if d else None
    if toks[0] in _ASKING:
        return None
    toks = _fix_in(toks)
    extra = [t for t in toks if isinstance(t, str) and t not in _TIME and not t.startswith("пол")]
    if extra and pending["intent"] == "alarm_set":
        return None
    p = _time(toks, pending["intent"], now)
    if p and p.intent == "reminder_set":
        p.slots["text"] = slots.get("text") or (rules._reminder_text(["напомни", *toks]) if extra else "")
    return p
