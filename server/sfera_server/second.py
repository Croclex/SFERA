"""Второе прослушивание: короткую фразу, в которой правила не нашли команду,
Whisper слушает ещё раз с подсказкой про радио, плеер и обновление.

В обычную подсказку эти слова не добавлены: на неразборчивой речи Whisper
повторяет саму подсказку («Выключи радио. Нажми плей»). Поэтому второй ответ
принимается, только если он целиком — одна известная команда и похож на то,
что расслышано в первый раз."""

import re
from datetime import datetime
from difflib import SequenceMatcher

from . import radio, rules
from .rules import Parsed

HINT = "Включи радио. Выключи радио. Нажми плей. Обнови прошивку."
MAX_S = 5.0       # длиннее — это не короткая команда (с тишиной вокруг)
MAX_WORDS = 5
MIN_ALIKE = 0.45  # похожесть букв двух ответов: «Нави прошивку» — «Обнови прошивку»

_PLAY = re.compile(r"(включи|поставь) радио(?: ?(.+))?")  # и слитно: «радиомаяк»

# «Какие установлены будильники?», «Какие у меня будильники?», «Какой будильник стоит?»
_ALARMS = re.compile(r"как(?:ие|ой)(?: у меня)?(?: установлены?| стоят| стоит| есть)? будильники?(?: у меня)?(?: установлены?| стоят| стоит| есть)?")


def _norm(text: str) -> str:
    return re.sub(r"[^а-яa-z0-9 ]+", "", re.sub(r"[\s-]+", " ", text.lower().replace("ё", "е"))).strip()


def alike(a: str, b: str) -> float:
    return SequenceMatcher(None, _norm(a).replace(" ", ""), _norm(b).replace(" ", ""), autojunk=False).ratio()


def worth(text: str, seconds: float) -> bool:
    """Стоит ли слушать ещё раз."""
    return seconds <= MAX_S and 0 < len(_norm(text).split()) <= MAX_WORDS


def command(first: str, again: str, now: datetime) -> Parsed | None:
    """Команда из второго ответа again или None."""
    t = _norm(again)
    m = _PLAY.fullmatch(t)
    if t == "выключи радио":
        # не играет — ослышка: на деле, скорее, «включи». Но если «выключи»
        # слышно оба раза («Выключи район»), верим и когда радио уже молчит
        ok = radio.heard_recently() or _norm(first).startswith("выключ")
    elif m:
        ok = not m[2] or m[2] in rules.MAYAK_MISHEARD or (radio.match(f"радио {m[2]}") is not None and len(m[2].split()) <= 2)  # только станции из списка
    else:
        ok = t in ("нажми плей", "обнови прошивку", "сколько времени", "который час") or bool(_ALARMS.fullmatch(t))
    return rules.parse(again, now) if ok and alike(first, again) >= MIN_ALIKE else None
