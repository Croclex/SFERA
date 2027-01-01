"""Тексты ответов колонки. Числа пишутся словами с согласованием — так их
правильно читает синтезатор. Фразы построены так, чтобы обходиться
именительным и винительным падежами числительных."""

from datetime import datetime, timedelta

from . import crypto, fiat, wear, weather, weather_text
from .numbers import with_unit, words
from .rules import Parsed

DAY_WORDS = {"today": "сегодня", "tomorrow": "завтра", "after_tomorrow": "послезавтра"}
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
              "октября", "ноября", "декабря"]
_ORD_U = ["", "первое", "второе", "третье", "четвёртое", "пятое", "шестое", "седьмое", "восьмое", "девятое",
          "десятое", "одиннадцатое", "двенадцатое", "тринадцатое", "четырнадцатое", "пятнадцатое",
          "шестнадцатое", "семнадцатое", "восемнадцатое", "девятнадцатое"]


def ordinal_day(d: int) -> str:
    if d < 20:
        return _ORD_U[d]
    t, u = divmod(d, 10)
    tens = {2: "двадцат", 3: "тридцат"}[t]
    return tens + "ое" if u == 0 else f"{tens}ь {_ORD_U[u]}"


def clock_words(h: int, m: int, case: str = "acc") -> str:
    """«семь часов тридцать минут», «двадцать один час одну минуту» (acc)."""
    s = with_unit(h, "час", "часа", "часов")
    if m:
        one = "минуту" if case == "acc" else "минута"
        s += " " + with_unit(m, one, "минуты", "минут", "f", case)
    return s


def duration_words(seconds: int) -> str:
    """Винительный падеж: «час», «пять минут», «одну минуту тридцать секунд»."""
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    if h == 1 and not m and not s:
        return "час"
    parts = []
    if h:
        parts.append(with_unit(h, "час", "часа", "часов"))
    if m:
        parts.append(with_unit(m, "минуту", "минуты", "минут", "f", "acc"))
    if s:
        parts.append(with_unit(s, "секунду", "секунды", "секунд", "f", "acc"))
    return " ".join(parts)


def alarm_list_reply(alarms: list[dict]) -> str:
    """Список будильников платы: [{"hour": 7, "minute": 30, "day": "tomorrow"}, …]."""
    if not alarms:
        return "Будильников нет."
    items = [f"на {clock_words(a['hour'], a['minute'])}, {DAY_WORDS.get(a.get('day'), '')}".rstrip(", ")
             for a in alarms]
    if len(items) == 1:
        return f"Будильник {items[0]}."
    return "Будильники: " + "; ".join(items) + "."


def timer_left_reply(seconds: int) -> str:
    if seconds <= 0:
        return "Таймер не запущен."
    if seconds >= 120:  # секунды на длинном таймере не нужны
        seconds = (seconds + 30) // 60 * 60
    return f"Таймер прозвенит через {duration_words(seconds)}."


def _what(text: str) -> str:
    return f": {text}" if text and text != "напоминание" else ""


def left_reply(s: dict, only_reminder: bool = False) -> str:
    """Сколько осталось, по данным платы: секунды до таймера, ближайшего
    напоминания (text — его текст) и будильника; нет — ключа нет."""
    def after(seconds: int) -> str:
        if seconds >= 120:
            seconds = (seconds + 30) // 60 * 60
        return duration_words(max(1, seconds))

    parts = []
    if not only_reminder and "timer" in s:
        parts.append(f"Таймер прозвенит через {after(s['timer'])}.")
    if "reminder" in s:
        parts.append(f"Напоминание через {after(s['reminder'])}{_what(s.get('text', ''))}.")
    if only_reminder:
        return parts[0] if parts else "Напоминаний нет."
    if not parts and "alarm" in s:
        parts.append(f"Будильник прозвенит через {after(s['alarm'])}.")
    return " ".join(parts) or "Таймер не запущен, напоминаний тоже нет."


def reminder_list_reply(items: list[dict], total: int) -> str:
    """Напоминания платы, от ближайшего. В запрос помещаются не все: total —
    сколько их всего."""
    if not items:
        return "Напоминаний нет."
    said = [f"{DAY_WORDS.get(r.get('day'), '')} в {clock_words(r['hour'], r['minute'])}{_what(r.get('text', ''))}".strip()
            for r in items]
    if total <= 1:
        return f"Одно напоминание, {said[0]}."
    more = f" И ещё {words(total - len(items), 'n')}." if total > len(items) else ""
    return f"Напоминания. {'. '.join(x[0].upper() + x[1:] for x in said)}.{more}"


def weather_reply(city: str | None, when: str, default_city: str, advice: str | None = None) -> str:
    """advice — не погода, а совет по ней: «clothes» или «umbrella» (wear.py)."""
    place = weather.geocode(city or default_city)
    if place is None:
        return f"Не нашла город {city}." if city else "Не получилось узнать погоду."
    fc = weather.forecast(place)
    # Свой город не называем: и так понятно, о чём речь
    where = ""
    if city and place != weather.geocode(default_city):
        where = " в " + weather.prepositional(place.name)
    if advice:
        return wear.reply(fc, when, advice, where)
    if when in ("now", "today"):
        return weather_text.today(fc, where)
    return weather_text.day(fc, {"tomorrow": 1, "after_tomorrow": 2}[when], where)


def build(p: Parsed, now: datetime, default_city: str) -> str | None:
    """Текст ответа или None, если плата отвечает сама (список будильников)."""
    s = p.slots
    i = p.intent
    if i == "alarm_set":
        return f"Будильник на {clock_words(s['hour'], s['minute'])}, {DAY_WORDS[s['day']]}."
    if i == "reminder_set":
        if not s.get("text"):
            return "О чём напомнить?"
        what = f": {s['text']}" if s["text"] != "напоминание" else ""
        return f"Напомню {DAY_WORDS[s['day']]} в {clock_words(s['hour'], s['minute'])}{what}."
    if i in ("alarm_cancel", "reminder_cancel"):
        what = "будильник" if i == "alarm_cancel" else "напоминание"
        if s.get("all"):
            return f"Удаляю все {'будильники' if i == 'alarm_cancel' else 'напоминания'}."
        if "hour" in s:
            return f"Отменяю {what} на {clock_words(s['hour'], s['minute'])}."
        return f"Отменяю {what}."
    if i == "alarm_list":
        # Из фразы — None: список будильников знает только плата, она пришлёт
        # его в /v1/intent, тогда слот alarms заполнен
        return alarm_list_reply(s["alarms"]) if "alarms" in s else None
    if i == "timer_left":
        return timer_left_reply(s["seconds"]) if "seconds" in s else None
    if i in ("left", "reminder_left"):  # из фразы — None: данные пришлёт плата
        return left_reply(s, i == "reminder_left") if s.get("board") else None
    if i == "reminder_list":
        return reminder_list_reply(s["items"], s["total"]) if "items" in s else None
    if i == "timer_set":
        return f"Таймер на {duration_words(s['seconds'])}."
    if i == "timer_cancel":
        return "Таймер отменён."
    if i == "weather":
        return weather_reply(s.get("city"), s.get("when", "today"), default_city, s.get("wear"))
    if i == "crypto":
        return crypto.reply(s, now.date())
    if i == "fiat":
        return fiat.reply(s, now.date())
    if i == "time":
        return f"Сейчас {clock_words(now.hour, now.minute, 'nom')}."
    if i == "date":
        return f"Сегодня {WEEKDAYS[now.weekday()]}, {ordinal_day(now.day)} {MONTHS_GEN[now.month - 1]}."
    if i == "update_check":
        return "Проверяю обновления."
    if i == "alarm_snooze":
        return "Хорошо, разбужу через десять минут."
    if i == "bye":
        return "Пожалуйста! Обращайтесь." if s.get("thanks") else "Хорошо, до связи!"
    if i == "volume_set":
        return f"Громкость {words(s['level'], 'f')}."
    if i == "volume_up":
        return "Сделала громче."
    if i == "volume_down":
        return "Сделала тише."
    if i == "music_pause":
        return "Ставлю на паузу."
    if i == "music_resume":
        return "Включаю музыку."
    if i == "music_button":
        return "Нажимаю плей."
    if i == "music_play":
        return "Своей музыки пока нет, но могу включить радио. Скажите: включи радио."
    if i in ("radio_play", "radio_next"):
        if s.get("say"):
            return f"Включаю {s['say']}."
        q = s.get("query", "")
        return f"Не нашла радиостанцию {q}." if q else "Не нашла радиостанцию."
    if i == "radio_stop":
        return "Выключила радио."
    if i == "cancelled":
        return "Хорошо, не буду."
    if i == "repeat":
        return s.get("answer") or "Пока нечего повторять."
    if i == "answer":
        return s.get("answer") or "Не знаю, что ответить."
    reason = s.get("reason", "")
    if reason.startswith("alarm_set"):
        return "На какое время поставить будильник?"
    if reason.startswith("reminder_set"):
        return "Когда напомнить?"
    if reason.startswith("timer"):
        return "На сколько поставить таймер?"
    if reason in ("empty", "ack"):  # «Окей» — просто слушаем дальше
        return None
    if reason == "noise":
        return "Не расслышала из-за шума. Скажите погромче или ближе ко мне."
    return "Не поняла. Повторите, пожалуйста."


def relative_day(now: datetime, delta_seconds: int) -> tuple[int, int, str]:
    t = now + timedelta(seconds=delta_seconds)
    days = (t.date() - now.date()).days
    return t.hour, t.minute, {0: "today", 1: "tomorrow"}.get(days, "after_tomorrow")
