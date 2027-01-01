"""«Что надеть на улицу?», «Нужен зонт?» — совет по прогнозу.

question() узнаёт вопрос (его зовут правила), reply() отвечает по почасовому
прогнозу (weather.forecast). Одежда — по тому, как ощущается: ветер и
влажность там уже учтены. Чистые функции без сети (tests/test_wear.py).
"""

from . import weather_text as wt

# Ощущается от стольких градусов → что надеть (винительный падеж)
CLOTHES = [
    (27, "самое лёгкое и головной убор"),
    (22, "футболку"),
    (17, "футболку и лёгкую кофту"),
    (12, "кофту или лёгкую куртку"),
    (4, "куртку"),
    (-3, "тёплую куртку и шапку"),
    (-12, "зимнюю куртку, шапку и перчатки"),
    (-99, "пуховик, шапку, шарф и тёплые перчатки"),
]
# Что взять с собой, если потом станет холоднее на столько уровней и больше
LAYER_DIFF = 6
LAYERS = [(15, "лёгкую кофту"), (8, "кофту"), (-3, "куртку потеплее"), (-99, "шапку и перчатки")]

DRESS = ("надеть", "надевать", "надену", "одеть", "одевать", "одену", "одеваться", "одеться")
ITEMS = ("куртк", "шапк", "кофт", "перчатк", "шарф")
TAKE = {"взять", "брать", "нужен", "нужна", "нужны", "нужно", "надо", "понадобится", "пригодится", "захватить"}
# Фраза только из этих слов: «что надеть на свадьбу» — вопрос не о погоде
FILLER = {"что", "чего", "че", "как", "какую", "какая", "какой", "мне", "нам", "лучше", "бы", "стоит", "можно", "сегодня", "завтра",
          "послезавтра", "сейчас", "утром", "днем", "вечером", "на", "улицу", "улице", "прогулку", "работу", "школу",
          "садик", "в", "во", "ну", "а", "и", "ли", "с", "собой", "сфера", "скажи", "подскажи", "посоветуй", "пожалуйста",
          "по", "погоде", "погода", "такую", "тогда", "из", "одежды", "потеплее", "тепло", "выйти", "идти", "пойти", "гулять",
          "выходить", "чтобы", "не", "замерзнуть", "будет", "там", "так", "да", "нет", "или", "все", "таки", "же"}
UMBRELLA_HEARD = {"зон", "зонд"}  # «Зон нужен?» — так Whisper слышит «зонт»
# Вопрос о зонте узнаётся и в длинной фразе («я хочу знать, нужен зонт или нет»), если в ней нет таких слов
NOT_WEATHER = ("как", "почему", "зачем", "где", "куда", "сколько", "кто", "куп", "подар", "нов", "сто", "цвет", "пляж")


def question(toks: list, is_place) -> tuple[str, str | None] | None:
    """(«clothes» или «umbrella», город) либо None. is_place(слово) — это
    географическое название."""
    if not all(isinstance(t, str) for t in toks):
        return None
    dress = any(t in DRESS for t in toks)
    take = any(t in TAKE for t in toks)
    named = any(t.startswith("зонт") for t in toks)
    umbrella = named or bool(UMBRELLA_HEARD & set(toks))
    loose = named and take and not any(t.startswith(NOT_WEATHER) for t in toks)
    item = any(t.startswith(ITEMS) for t in toks)
    if umbrella and take:
        kind = "umbrella"
    elif dress and (item or {"что", "чего", "че", "как"} & set(toks)) or item and take:
        kind = "clothes"
    else:
        return None
    city: list[str] = []
    for i, t in enumerate(toks):
        if t in FILLER or t in DRESS or t in TAKE or t in UMBRELLA_HEARD or \
                t.startswith(("зонт", *ITEMS)):
            continue
        after = i > 0 and (toks[i - 1] in ("в", "во") or city and toks[i - 1] == city[-1])
        if after and is_place(t):
            city.append(t)
        elif not loose:
            return None
    return kind, " ".join(city) or None


def _pick(table: list, feels: int) -> str:
    return next(what for limit, what in table if feels >= limit)


def _window(fc: dict, when: str) -> tuple[int, int, str]:
    """Часы, на которые совет (от полуночи сегодня), и как назвать их целиком."""
    if when in ("tomorrow", "after_tomorrow"):
        base = 24 if when == "tomorrow" else 48
        return base + 8, base + 21, "весь день"
    h = fc["now"]["hour"]
    if 5 <= h < 17:
        return h, 21, "до вечера"
    return h, h + 5, "весь вечер" if 17 <= h < 20 else "всю ночь"


def _umbrella(fc: dict, a: int, b: int, whole: str, today: bool) -> str:
    rain, need = wt.precipitation(fc, a, b, whole)
    rows = wt._rows(fc, a + 1, b)
    if "снег" in rain and "дождь" not in rain:
        return f"Зонт не нужен, но {rain}."
    if need:
        return f"Да, возьмите зонт: {rain}."
    if rain and max(r["gust"] for r in rows) >= wt.GUST_STRONG:
        return f"Зонт не поможет, будет сильный ветер: {rain}. Лучше дождевик."
    if rain.startswith("возмож"):
        return f"Возьмите на всякий случай: {rain}."
    if rain:
        return f"Можно обойтись без зонта: {rain}."
    if today and fc["now"]["code"] >= 51 and fc["now"]["code"] not in wt.SNOW:
        return "Дождь идёт сейчас, но скоро закончится."
    return "Зонт не нужен, дождя не будет."


def reply(fc: dict, when: str, kind: str = "clothes", where: str = "") -> str:
    a, b, whole = _window(fc, when)
    today = when in ("now", "today")
    if kind == "umbrella":
        return _umbrella(fc, a, b, whole, today)

    rows = wt._rows(fc, a + 1 if today else a, b)
    if today:
        start = fc["now"]
    else:  # днём, когда обычно выходят
        start = max((r for r in wt._rows(fc, a + 2, a + 9)), key=lambda r: r["feels"])
    t, feels = start["temp"], start["feels"]
    cold = min(rows, key=lambda r: r["feels"])
    warm = max(rows, key=lambda r: r["feels"])
    sign = min(t, feels, cold["temp"], warm["temp"]) <= 0 < max(t, feels, cold["temp"], warm["temp"])

    head = ("Сейчас" if today else {"tomorrow": "Завтра днём", "after_tomorrow": "Послезавтра днём"}[when]) + where
    say = f"{head} {wt.temp(t, sign)}"
    if abs(feels - t) >= wt.FEELS_DIFF:
        say += f", ощущается как {wt.temp(feels, sign)}"
    out = [f"{say}. Наденьте {_pick(CLOTHES, feels)}."]

    if feels - cold["feels"] >= LAYER_DIFF and _pick(CLOTHES, feels) != _pick(CLOTHES, cold["feels"]):
        hour = next(k for k in range(a, b + 1) if fc["hours"].get(k) is cold) % 24
        part = "ночью" if hour < 5 else "утром" if hour < 12 else "днём" if hour < 17 else "вечером"
        out.append(f"{part.capitalize()} будет {wt.temp(cold['temp'], sign)}, возьмите ещё {_pick(LAYERS, cold['feels'])}.")
    elif today and warm["feels"] - feels >= LAYER_DIFF and _pick(CLOTHES, feels) != _pick(CLOTHES, warm["feels"]):
        out.append(f"Потом потеплеет до {wt.temp_gen(warm['temp'], sign)}, одевайтесь слоями.")

    rain, umbrella = wt.precipitation(fc, a, b, whole)
    if rain:
        tail = ""
        if umbrella:
            tail = ", возьмите зонт"
        elif "снег" in rain or "ледяной" in rain:
            tail = ", обувь лучше непромокаемая"
        elif rain.startswith("возмож"):
            tail = ", зонт не помешает"
        out.append(wt._up(rain) + tail + ".")
    wind = wt._wind(rows)
    if wind:
        out.append(wind)
    return " ".join(out)
