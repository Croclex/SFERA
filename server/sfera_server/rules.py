"""Разбор фраз правилами (без LLM): будильник, таймер, напоминание, погода,
время, дата, громкость, музыка.

Даты считает код: из фразы берутся часы и минуты, «сегодня или завтра»
определяется по текущему времени. Всё, что правила не поняли, уходит в LLM.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import rates, wear, weather
from .numbers import ORDINAL_GEN, tokens_with_numbers


@dataclass
class Parsed:
    intent: str
    slots: dict = field(default_factory=dict)


HOUR_UNIT = {"час", "часа", "часов", "ч"}
MIN_UNIT = {"минута", "минуту", "минуты", "минут", "мин"}
SEC_UNIT = {"секунда", "секунду", "секунды", "секунд", "сек"}
DAY_WORDS = {"сегодня", "завтра", "послезавтра"}
DAYPART = {"утра", "утром", "дня", "днем", "вечера", "вечером", "ночи", "ночью"}
CANCEL = {"отмени", "отменить", "удали", "удалить", "выключи", "сними", "убери", "отключи", "стоп", "останови",
          "остановить", "сбрось", "выруби"}
ALL_WORDS = {"все", "всё"}
# Конец разговора: фраза целиком из этих слов и хотя бы одно ключевое
BYE_KEYS = {"отбой", "хватит", "стоп", "выключи", "выключись", "замолчи", "тихо", "пока", "свидания", "спасибо", "конец", "закончили", "достаточно", "все", "всё"}
BYE_WORDS = BYE_KEYS | {"все", "всё", "до", "больше", "ничего", "не", "надо", "нужно", "сфера", "ладно", "хорошо",
                        "ок", "окей", "на", "этом", "это", "тебе", "большое", "разговор", "разговора", "спокойной",
                        "ночи", "связи"}
# «Окей», «хорошо, понятно» — услышали ответ, отвечать нечего
ACK_KEYS = {"окей", "ок", "okay", "ok", "хорошо", "ладно", "ясно", "понятно", "понял", "поняла", "принято", "отлично",
            "ага", "угу"}
ACK_WORDS = ACK_KEYS | {"ну", "а", "да", "все", "вот", "и", "тогда", "сфера"}
# Кнопка PLAY Bluetooth-колонки: фраза целиком из этих слов и ключевое
PLAYER_FILLER = {"поставь", "сделай", "на", "в", "мне", "пожалуйста", "блютуз", "колонку", "колонке", "колонки", "радио",
                 "сфера", "ну", "а", "кнопку", "давай", "ка", "дальше", "снова", "опять", "эту", "мою", "с"}
PLAYER_MUSIC = ("музык", "песн", "трек", "воспроизведени")
PLAYER_RESUME = {"продолжи", "продолжить", "продолжим"}  # сами по себе; «продолжай» — только о музыке
PLAYER_ON = {"включи", "запусти", "вруби", "играй", "верни", "продолжай"} | PLAYER_RESUME
PLAYER_BUTTON = {"плей", "плэй", "play"}
# Громкость на шаг: «громче», «сделай потише», «прибавь звук»
LOUDER = {"громче", "погромче"}
QUIETER = {"тише", "потише", "тиши", "потиши"}  # «тиши» — так иногда пишет Whisper
VOLUME_UP_VERBS = ("прибав", "увелич", "подними", "повысь")
VOLUME_DOWN_VERBS = ("убав", "уменьш", "опусти", "понизь", "сбавь")
WHEN_WORDS = {"сегодня", "завтра", "послезавтра", "сейчас", "на", "будет", "ли", "днем", "вечером", "утром",
              "ночью", "в", "во", "выходные", "неделе", "неделю", "какая", "какой", "погода", "погоду"}


def _is_int(t) -> bool:
    return isinstance(t, int) and not isinstance(t, bool)


def _has(toks: list, *stems: str) -> bool:
    return any(isinstance(t, str) and t.startswith(s) for t in toks for s in stems)


# --- Время суток --------------------------------------------------------------------
@dataclass
class Clock:
    hour: int
    minute: int
    end: int  # индекс токена после выражения


def _ordgen(t) -> int | None:
    return ORDINAL_GEN.get(t) if isinstance(t, str) else None


def find_clock(toks: list) -> Clock | None:
    """Первое выражение времени суток в токенах."""
    n = len(toks)
    for i, t in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < n else None
        nxt2 = toks[i + 2] if i + 2 < n else None
        if t == "полдень":
            return Clock(12, 0, i + 1)
        if t == "полночь":
            return Clock(0, 0, i + 1)
        # «полвосьмого», «пол восьмого», «половина восьмого»
        if isinstance(t, str) and t.startswith("пол") and _ordgen(t[3:]):
            h = _ordgen(t[3:])
            return Clock((h - 1) or 12, 30, i + 1)
        if t in ("пол", "половина", "половину", "половине") and _ordgen(nxt):
            h = _ordgen(nxt)
            return Clock((h - 1) or 12, 30, i + 2)
        if t == "четверть" and _ordgen(nxt):
            h = _ordgen(nxt)
            return Clock((h - 1) or 12, 15, i + 2)
        # «без четверти восемь», «без пятнадцати восемь», «без десяти минут девять»
        if t == "без":
            j = i + 1
            if j < n and toks[j] == "четверти":
                m, j = 15, j + 1
            elif j < n and _is_int(toks[j]) and 0 < toks[j] < 60:
                m, j = toks[j], j + 1
                if j < n and toks[j] in MIN_UNIT:
                    j += 1
            else:
                continue
            if j < n and _is_int(toks[j]) and 1 <= toks[j] <= 24:
                h = toks[j]
                return Clock((h - 1) % 24 if h > 1 else 12, 60 - m, j + 1)
            continue
        # «на час ночи», «в час дня»: «час» без числа — это 1
        if t == "час" and i and toks[i - 1] in ("на", "в") and (nxt is None or nxt in DAYPART):
            return Clock(1, 0, i + 1)
        # «на 645», «в 1930»: Whisper иногда склеивает часы и минуты в одно число
        prev0 = toks[i - 1] if i else None
        if _is_int(t) and 100 <= t <= 2359 and t % 100 < 60 and prev0 in ("на", "в", "к"):
            return Clock(t // 100, t % 100, i + 1)
        if not _is_int(t) or t > 24:
            continue
        # «7:30»
        if nxt == ":" and _is_int(nxt2):
            return Clock(t % 24, nxt2, i + 3)
        # «семь часов тридцать минут», «семь часов»
        if nxt in HOUR_UNIT:
            j = i + 2
            m = 0
            if j < n and _is_int(toks[j]) and toks[j] < 60:
                m, j = toks[j], j + 1
                if j < n and toks[j] in MIN_UNIT:
                    j += 1
            elif j < n and toks[j] == "ровно":
                j += 1
            return Clock(t % 24, m, j)
        # «семь тридцать», «семь ноль пять», «семь ноль ноль»
        if _is_int(nxt) and nxt < 60 and nxt2 not in MIN_UNIT | HOUR_UNIT | SEC_UNIT:
            if nxt == 0 and _is_int(nxt2) and nxt2 < 10:
                return Clock(t % 24, nxt2, i + 3)
            return Clock(t % 24, nxt, i + 2)
        # «на семь», «в семь утра» — только после предлога, иначе это любое число
        prev = toks[i - 1] if i else None
        if prev in ("на", "в", "к") and nxt not in MIN_UNIT | SEC_UNIT:
            return Clock(t % 24, 0, i + 1)
    return None


def resolve_clock(c: Clock, toks: list) -> tuple[int, int]:
    """«утра/дня/вечера/ночи» → 24-часовое время. Без них время понимается
    буквально в 24-часовом формате: «семь тридцать» — 07:30, «девятнадцать
    тридцать» — 19:30 (команды 10 и 11 из списка)."""
    h, m = c.hour, c.minute
    part = next((t for t in toks if t in DAYPART), None)
    if part in ("утра", "утром"):
        return (0 if h == 12 else h), m
    if part in ("дня", "днем"):
        return (h + 12 if 1 <= h <= 6 else h), m
    if part in ("вечера", "вечером"):
        return (h + 12 if h < 12 else h), m
    if part in ("ночи", "ночью"):
        if h == 12:
            return 0, m
        return (h + 12 if 9 <= h < 12 else h), m
    return h % 24, m


def day_for(h: int, m: int, toks: list, now: datetime) -> str:
    if "послезавтра" in toks:
        return "after_tomorrow"
    if "завтра" in toks:
        return "tomorrow"
    if "сегодня" in toks:
        return "today"
    return "today" if (h, m) > (now.hour, now.minute) else "tomorrow"


# --- Длительность ------------------------------------------------------------------
def find_duration(toks: list, start: int = 0) -> tuple[int, int, int] | None:
    """Длительность в секундах с позиции start. Возвращает (секунды, начало, конец)."""
    total = 0.0
    first = None
    i = start
    n = len(toks)
    last_unit = None
    while i < n:
        t = toks[i]
        nxt = toks[i + 1] if i + 1 < n else None
        if t in ("полчаса", "получаса"):
            total += 1800
        elif t in ("полминуты", "полминутки"):
            total += 30
        elif t in ("полтора", "полторы") and nxt in HOUR_UNIT | MIN_UNIT | SEC_UNIT:
            total += 1.5 * _unit_seconds(nxt)
            last_unit = nxt
            i += 1
        elif _is_int(t):
            half = 0.0
            j = i + 1
            if j + 1 < n and toks[j] == "с" and toks[j + 1] in ("половиной", "половинкой"):
                half, j = 0.5, j + 2
            if j < n and toks[j] in HOUR_UNIT | MIN_UNIT | SEC_UNIT:
                total += (t + half) * _unit_seconds(toks[j])
                last_unit = toks[j]
                i = j
            elif last_unit in HOUR_UNIT and t < 60:
                total += t * 60  # «час двадцать»
                last_unit = "минут"
            elif last_unit in MIN_UNIT and t < 60:
                total += t  # «пять минут тридцать»
                last_unit = "секунд"
            else:
                break
        elif t in ("час", "минуту", "минутку", "секунду") and last_unit is None:
            total += _unit_seconds(t)
            last_unit = t
        elif t == "и" and first is not None:
            pass
        else:
            if first is not None:
                break
            i += 1
            continue
        if first is None:
            first = i
        i += 1
    if not total:
        return None
    return int(round(total)), first, i


def _unit_seconds(u: str) -> int:
    if u in HOUR_UNIT:
        return 3600
    if u in MIN_UNIT or u in ("минутку",):
        return 60
    return 1


def _drop_bye(text: str) -> str | None:
    """Фраза без отдельных предложений «Отбой.»; None — их нет. «Отбой?» и
    «отбой» внутри предложения («что значит отбой») не считаются."""
    parts = re.findall(r"[^.!?…]+[.!?…]*", text)
    rest = [p for p in parts if "?" in p or not (w := tokens_with_numbers(p)) or set(w) - {"отбой", "сфера"}
            or "отбой" not in w]
    return None if len(rest) == len(parts) else "".join(rest)


# --- Намерения ---------------------------------------------------------------------
def parse(text: str, now: datetime, quotes: list = (), aside: bool = False) -> Parsed | None:
    """quotes, aside — прошлые вопросы о курсах в этом разговоре (Dialog)."""
    toks = tokens_with_numbers(text)
    if not toks:
        return None

    # «Отбой», «всё, спасибо», «до свидания» — колонка прощается и перестаёт слушать
    if all(t in BYE_WORDS for t in toks) and any(t in BYE_KEYS for t in toks):
        return Parsed("bye", {"thanks": "спасибо" in toks})
    if all(t in ACK_WORDS for t in toks) and any(t in ACK_KEYS for t in toks):
        return Parsed("none", {"reason": "ack"})
    # «Отбой» на фоне телевизора или разговора: в записи есть и чужая речь. Если
    # остальное — понятная команда («Поставь таймер на пять минут. Отбой»), она важнее
    rest = _drop_bye(text)
    if rest is not None:
        command = parse(rest, now, quotes, aside)
        return command if command and command.intent != "none" else Parsed("bye", {"thanks": False})

    # «Обнови прошивку», «обновись», «проверь обновления» — плата идёт на
    # GitHub (src/ota.cpp) и сама говорит, что нашла
    if _has(toks, "обнов") and (len(toks) <= 2 or _has(toks, "прошивк", "себя", "систем", "есть", "провер")):
        return Parsed("update_check")

    # «Отложи», «отложи будильник» — плата откладывает звонящий будильник
    # на ALARM_SNOOZE_MIN
    if _has(toks, "отлож"):
        return Parsed("alarm_snooze")

    left = _left(toks)
    if left:
        return left

    if _has(toks, "будильник", "разбуд"):
        if any(t in CANCEL for t in toks):
            return Parsed("alarm_cancel", _cancel_slots(toks))
        if _has(toks, "какие", "какой", "список", "сколько", "стоят", "установлен"):
            return Parsed("alarm_list")
        return _timed("alarm_set", toks, now)

    if _has(toks, "таймер", "засеки"):
        if any(t in CANCEL for t in toks):
            return Parsed("timer_cancel")
        d = find_duration(toks)
        if d:
            return Parsed("timer_set", {"seconds": d[0]})
        return Parsed("none", {"reason": "timer_no_duration"})

    # «Повтори» — последний ответ; «назови точные цифры» — последний курс
    again = _repeat(toks)
    if again:
        if again == "figures" and quotes:
            return Parsed(quotes[-1][0], dict(quotes[-1][1]))
        return Parsed("repeat")

    # «Напомни, как изменилась цена» — вопрос, а не напоминание
    if toks[0] == "напомни":
        rate = rates.find(text, now.date(), quotes, aside)
        if rate:
            return Parsed(*rate)

    if _has(toks, "напомни", "напомина"):
        if any(t in CANCEL for t in toks):
            return Parsed("reminder_cancel", _cancel_slots(toks))
        p = _timed("reminder_set", toks, now)
        # Без времени колонка его спросит, а текст уже известен
        p.slots["text"] = _reminder_text(toks)
        return p

    # «Что надеть на улицу?», «Завтра нужен зонт?»
    advice = wear.question(toks, weather.is_place)
    if advice:
        return Parsed("weather", {"when": _weather_when(toks), "city": advice[1], "wear": advice[0]})

    if _has(toks, "погод", "градус", "температур"):
        return Parsed("weather", {"when": _weather_when(toks), "city": _city(toks)})

    # «Какой курс биткоина», «сто долларов в рублях», «сколько стоил доллар год
    # назад», «насколько он вырос»
    rate = rates.find(text, now.date(), quotes, aside)
    if rate:
        return Parsed(*rate)

    joined = " ".join(str(t) for t in toks)
    if "который час" in joined or "сколько времени" in joined or "сколько сейчас времени" in joined \
            or joined in ("время", "сколько время"):
        return Parsed("time")
    if ("число" in toks or "дата" in toks or "день недели" in joined or "какой сегодня день" in joined) \
            and _has(toks, "како", "сегодня"):
        return Parsed("date")

    # «громкость пять» — уровень; «уменьши громкость на три» — на сколько шагов
    if "громкость" in toks and not _has(toks, *VOLUME_UP_VERBS, *VOLUME_DOWN_VERBS):
        lvl = next((t for t in toks if _is_int(t)), None)
        if lvl is not None and 0 <= lvl <= 10:
            return Parsed("volume_set", {"level": max(1, lvl)})
    step = _volume_step(toks)
    if step:
        return step

    player = _player(toks)
    if player:
        return player

    radio = _radio(toks, text)
    if radio:
        return radio

    if _has(toks, "музык", "песн", "трек", "плейлист", "альбом", "исполнител") and \
            _has(toks, "постав", "включ", "сыграй", "играй", "запусти"):
        return Parsed("music_play", {"query": _music_query(toks)})

    return None


_REPEAT_FILLER = set("пожалуйста еще раз последнее последний последнюю ответ фразу что ты сказала сказал мне о чем мы с "
                     "тобой говорили сейчас только это свой а ну я не можешь назови скажи точные точную точный цифры "
                     "цифру цифр сфера".split())


def _repeat(toks: list) -> str | None:
    """«Повтори», «что ты сказала», «не расслышал» → answer; «назови точные
    цифры» → figures. Только если во фразе нет ничего другого."""
    strs = [str(t) for t in toks]
    figures = _has(toks, "цифр") and _has(toks, "точн")
    if figures and len(strs) <= 5:  # Whisper: «точный цифр на зои» — «назови»
        strs = [t for t in strs if t not in ("на", "зои", "зови")]
    joined = " ".join(strs)
    key = {"повтори", "повторить", "расслышал", "расслышала"}
    if not (figures or key & set(strs) or "ты сказала" in joined or joined in ("еще раз", "еще раз пожалуйста")):
        return None
    if any(t not in _REPEAT_FILLER | key for t in strs):
        return None
    return "figures" if figures else "answer"


# --- Радио ---------------------------------------------------------------------------
RADIO_STEMS = ("радио", "радиостанц", "станци", "фм", "fm")
PLAY_STEMS = ("включ", "постав", "запусти", "вруби", "играй", "сыграй", "давай", "хочу")
RADIO_OFF_STEMS = ("выключ", "отключ", "выруб", "останов", "заткн", "хватит")  # «выключите», «выключай»
KEYS_MISHEARD = {"ключи", "ключ", "ключите", "ключить"}  # «Включи» и «Выключи» без начала
# «Выключи радио» → «Выключи радиум» (живой лог)
RADIO_MISHEARD = {"радиум", "радиом", "радия", "радиа", "радию", "радиу"}
FM_MISHEARD = {"фамилия", "фамилии"}  # «радио Бизнес ФМ» → «радиобизнеса фамилия»
# «радио Маяк» → «радиумоя», «радио моя» (живой лог); только сразу после «радио»
MAYAK_MISHEARD = {"моя", "мояк", "маяк", "маэк", "маят", "маяки"}
RADIO_WHOLE = ("станц", "приемник", "приёмник", "волн", "эфир", "передач", "управл", "актив", "техник")
NEXT_STEMS = ("следующ", "друг", "переключ", "смени", "поменя")
RADIO_FILLER = {"пожалуйста", "мне", "нам", "сфера", "на", "какое", "нибудь", "какую", "любое", "любую", "ну", "а",
                "можно", "можешь", "послушать", "слушать", "ка"}


def _radio_words(toks: list) -> list:
    """Исправляет расслышанное: «радиум» → «радио», «радиобизнес» → «радио
    бизнес», «фамилия» → «фм». Только в командах (есть «включи», «выключи»):
    «что такое радиум» — вопрос."""
    strs = [t for t in toks if isinstance(t, str)]
    if not (_has(strs, *PLAY_STEMS, *RADIO_OFF_STEMS) or any(t in CANCEL or t in KEYS_MISHEARD for t in strs)):
        return toks
    out: list = []
    for t in toks:
        if t in RADIO_MISHEARD:
            out.append("радио")
        elif isinstance(t, str) and t.startswith(("радиу", "радио")) and t[5:] in MAYAK_MISHEARD:
            out += ["радио", "маяк"]
        elif t in MAYAK_MISHEARD and out and out[-1] == "радио":
            out.append("маяк")
        elif isinstance(t, str) and t.startswith("радио") and len(t) >= 8 and not t[5:].startswith(RADIO_WHOLE):
            out += ["радио", t[5:]]
        else:
            out.append(t)
    return ["фм" if t in FM_MISHEARD else t for t in out] if "радио" in out else out


def _radio(toks: list, text: str) -> Parsed | None:
    """«Включи радио Маяк», «поставь Европу Плюс», «выключи радио»,
    «следующая станция». Станцию по названию выбирает radio.choose: query —
    фраза без глаголов и служебных слов (для поиска по каталогу), text —
    фраза целиком (для названий вроде «Русское радио»)."""
    from . import radio
    fixed = _radio_words(toks)
    if fixed != toks:
        toks, text = fixed, " ".join(str(t) for t in fixed)
    strs = [t for t in toks if isinstance(t, str)]
    has_radio = _has(strs, *RADIO_STEMS)
    if has_radio and (any(t in CANCEL for t in strs) or _has(strs, *RADIO_OFF_STEMS)):
        return Parsed("radio_stop")
    if has_radio and any(t in KEYS_MISHEARD for t in strs):
        # «Вы ключи радио» — «выключи»; «Ключи радио» — смотря играет ли оно. С
        # названием («Ключи радио Маяк») — включить
        toks = [t for t in toks if t not in KEYS_MISHEARD and t not in ("в", "вы")]
        named = [t for t in toks if not (isinstance(t, str) and (t.startswith(RADIO_STEMS) or t in RADIO_FILLER))]
        if not named and ("вы" in strs or radio.heard_recently()):
            return Parsed("radio_stop")
    if has_radio and _has(strs, *NEXT_STEMS):
        return Parsed("radio_next")
    if not has_radio and not (_has(strs, *PLAY_STEMS) and radio.match(text)):
        return None
    query = [str(t) for t in toks
             if not (isinstance(t, str) and (t.startswith(PLAY_STEMS) or t.startswith(RADIO_STEMS) or t in RADIO_FILLER))]
    return Parsed("radio_play", {"query": " ".join(query), "text": " ".join(str(t) for t in toks)})


def _player(toks: list) -> Parsed | None:
    """«Пауза», «выключи музыку» → music_pause; «продолжи», «включи музыку» →
    music_resume; «нажми плей» → music_button. Во всех случаях плата нажимает
    PLAY Bluetooth-колонки. Названо, что включить («музыку Queen»), — не сюда."""
    strs = [str(t) for t in toks]
    press = any(t in ("нажми", "жми") for t in strs)
    # «Нажми плей» Whisper слышит и как «Нажми, пли», «Ножми плей», «Подожди плей»
    button = [t for t in strs if t in PLAYER_BUTTON or (press and t in ("пли", "плеи", "плейер", "плеер"))]
    pause = [t for t in strs if t.startswith("пауз")]
    music = [t for t in strs if t.startswith(PLAYER_MUSIC)]
    off = [t for t in strs if t in CANCEL]
    on = [t for t in strs if t in PLAYER_ON]
    misheard = {t for t in strs if t == "подожди" or re.fullmatch(r"[а-я]{0,2}жми(те)?", t)} \
        if any(t in PLAYER_BUTTON for t in strs) else set()
    if set(strs) - PLAYER_FILLER - {"нажми", "жми"} - misheard - set(button + pause + music + off + on):
        return None
    if button and not off:
        return Parsed("music_button")
    if pause:
        # «Сними с паузы», «убери паузу»
        return Parsed("music_resume" if off or on else "music_pause")
    if music and off:
        return Parsed("music_pause")
    if (music and (on or "поставь" in strs)) or (on and set(on) <= PLAYER_RESUME and "радио" not in strs):
        return Parsed("music_resume")
    return None


def _volume_step(toks: list) -> Parsed | None:
    """«Громче», «ещё тише, тише», «громче на два», «убавь звук» → volume_up /
    volume_down на steps шагов (у колонки их 16; «громкость пять» — шкала 1…10)."""
    sound = _has(toks, "звук", "громкост")
    up = sum(t in LOUDER for t in toks) or (1 if sound and _has(toks, *VOLUME_UP_VERBS) else 0)
    down = sum(t in QUIETER for t in toks) or (1 if sound and _has(toks, *VOLUME_DOWN_VERBS) else 0)
    if bool(up) == bool(down):
        return None
    # «громче на два» — шагов столько, сколько названо
    n = next((t for t in toks if _is_int(t)), None)
    steps = n if n is not None and 1 <= n <= 9 else min(up or down, 9)
    return Parsed("volume_up" if up else "volume_down", {"steps": steps})


def _cancel_slots(toks: list) -> dict:
    """Отмена: время (если названо) или all — «удали все будильники»."""
    if any(t in ALL_WORDS for t in toks):
        return {"all": True}
    c = find_clock(toks)
    if not c:
        return {}
    h, m = resolve_clock(c, toks)
    return {"hour": h, "minute": m}


def in_seconds(seconds: int, now: datetime) -> dict:
    """Слоты «через N»: время с секундами, иначе «через две минуты», сказанное
    в 15:22:39, наступило бы в 15:24:00 — на 39 секунд раньше."""
    t = now + timedelta(seconds=seconds)
    slots = {"hour": t.hour, "minute": t.minute, "day": "today" if t.date() == now.date() else "tomorrow"}
    return {**slots, "second": t.second} if t.second else slots


_REMINDER_NOUN = ("напоминани", "напоминалк")
_SET_STEMS = ("постав", "созда", "установ", "добав", "сдела", "запиш", "перенес", "измени")
_LEFT_FILLER = set("сколько еще времени осталось остается там мне у меня скажи подскажи пожалуйста сейчас сфера а ну "
                   "до конца по на таймера таймеру таймере таймер".split())


def _left(toks: list) -> Parsed | None:
    """«Сколько осталось?» → left (таймер, а нет его — напоминание или
    будильник), «сколько до таймера» → timer_left, «сколько осталось до
    напоминания», «когда следующее напоминание» → reminder_left, «какие у меня
    напоминания» → reminder_list. Данные есть только у платы: она пришлёт их
    в /v1/intent."""
    strs = [str(t) for t in toks]
    if any(t in CANCEL for t in strs) or _has(toks, *_SET_STEMS) or any(_is_int(t) for t in toks):
        return None
    if _has(toks, *_REMINDER_NOUN):
        noun = next(i for i, t in enumerate(strs) if t.startswith(_REMINDER_NOUN))
        if _has(toks, "осталось", "остается") or "до" in strs[:noun] or "когда" in strs[:noun]:
            return Parsed("reminder_left")
        if _has(toks, "какие", "какое", "список", "сколько", "есть", "перечисл", "покажи", "назови", "прочитай"):
            return Parsed("reminder_list")
        return None
    if "сколько" not in strs or not ({"осталось", "остается"} & set(strs) or "таймера" in strs):
        return None
    if any(t not in _LEFT_FILLER for t in strs):
        return None  # «сколько дней осталось до Нового года»
    return Parsed("timer_left" if _has(toks, "таймер") else "left")


def _timed(intent: str, toks: list, now: datetime) -> Parsed:
    """Будильник или напоминание: абсолютное время или «через N минут»."""
    if "через" in toks:
        d = find_duration(toks, toks.index("через"))
        if d:
            return Parsed(intent, in_seconds(d[0], now))
    c = find_clock(toks)
    if not c:
        return Parsed("none", {"reason": f"{intent}_no_time"})
    h, m = resolve_clock(c, toks)
    return Parsed(intent, {"hour": h, "minute": m, "day": day_for(h, m, toks, now)})


def _reminder_text(toks: list) -> str:
    """«напомни мне купить хлеб в семь вечера» → «купить хлеб»;
    «напомни в 23:58 купить хлеб», «напомни через 5 минут выключить плиту» —
    текст после времени."""
    # «напомни …», «поставь напоминание …»; без такого слова — с начала фразы
    start = next((i + 1 for i, t in enumerate(toks) if isinstance(t, str) and t.startswith("напом")), 0)
    while start < len(toks) and toks[start] in ("мне", "нам", "пожалуйста", "что", "о", "об", "про"):
        start += 1
    stop = {"в", "во", "через", "завтра", "сегодня", "послезавтра", "к", "на", "утром", "вечером", "днем"}

    def take(i: int) -> list[str]:
        words = []
        for t in toks[i:]:
            if t in stop or _is_int(t):
                break
            words.append(str(t))
        return words

    words = take(start)
    if not words:  # время названо раньше текста
        end = None
        if "через" in toks:
            d = find_duration(toks, toks.index("через"))
            end = d[2] if d else None
        if end is None:
            c = find_clock(toks)
            end = c.end if c else None
        if end is not None:
            skip = stop | {"утра", "дня", "вечера", "ночи", "мне", "что", "о", "об", "про", "чтобы"}
            while end < len(toks) and (toks[end] in skip or _is_int(toks[end])):
                end += 1
            words = take(end)
    return " ".join(words)


def _weather_when(toks: list) -> str:
    if "послезавтра" in toks:
        return "after_tomorrow"
    if "завтра" in toks:
        return "tomorrow"
    if "сейчас" in toks or "окном" in toks or "улице" in toks:
        return "now"
    return "today"


def _city(toks: list) -> str | None:
    """Слова после «в/во» до служебного слова: «в нью-йорке», «в санкт петербурге»."""
    for i, t in enumerate(toks):
        if t in ("в", "во") and i + 1 < len(toks):
            words = []
            for w in toks[i + 1:]:
                if not isinstance(w, str) or w in WHEN_WORDS or w.startswith("градус"):
                    break
                words.append(w)
            if words and words[0] not in ("выходные", "окном"):
                return " ".join(words)
    return None


def _music_query(toks: list) -> str:
    keys = ("музык", "песн", "трек", "плейлист", "альбом", "исполнител", "группу")
    for i, t in enumerate(toks):
        if isinstance(t, str) and t.startswith(keys):
            return " ".join(str(x) for x in toks[i + 1:])
    return ""
