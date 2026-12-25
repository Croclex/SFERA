"""Ответ о погоде словами: из почасового прогноза (weather.forecast) — только
важное. Чистые функции без сети, поэтому проверяются тестами на выдуманной
погоде (tests/test_weather.py).

Числа — без «плюс» и «градусов», пока это понятно на слух: «днём до двадцати
шести». Знак нужен, когда рядом мороз, единица — у чисел меньше пяти.
"""

from collections import Counter
from datetime import datetime

from .numbers import with_unit, words, words_gen

GUST_WINDY = 12  # м/с: с таких порывов о ветре стоит сказать
GUST_STRONG = 17
FEELS_DIFF = 5   # «ощущается как» — при такой разнице с термометром
SAME_DIFF = 3    # разница температур, о которой стоит говорить

SNOW = {71, 73, 75, 77, 85, 86}
ICE = {56, 57, 66, 67}


# --- Числа и часы -----------------------------------------------------------------
def temp(t: int, sign: bool = False) -> str:
    """Именительный: «девятнадцать», «минус пять», «три градуса», «ноль градусов»."""
    pre = "минус " if t < 0 else "плюс " if t > 0 and sign else ""
    n = abs(t)
    return pre + (with_unit(n, "градус", "градуса", "градусов") if n < 5 else words(n))


def temp_gen(t: int, sign: bool = False) -> str:
    """Родительный, после «до» и «около»: «двадцати шести», «минус трёх градусов»."""
    if t == 0:
        return "нуля"
    pre = "минус " if t < 0 else "плюс " if sign else ""
    n = abs(t)
    return pre + words_gen(n) + ("" if n >= 5 else " градуса" if n == 1 else " градусов")


def _part(h: int) -> str:
    return "ночи" if h < 4 else "утра" if h < 12 else "дня" if h < 17 else "вечера"


def _hour(h: int, part: bool = True) -> str:
    """Час в родительном: «трёх дня», «часа ночи», «полудня», «полуночи»."""
    h %= 24
    if h == 0:
        return "полуночи"
    if h == 12:
        return "полудня"
    n = h % 12
    return ("часа" if n == 1 else words_gen(n)) + (" " + _part(h) if part else "")


def _from_to(a: int, b: int) -> str:
    same = a % 24 and b % 24 and a % 24 != 12 and b % 24 != 12 and _part(a % 24) == _part(b % 24)
    return f"с {_hour(a, not same)} до {_hour(b)}"


# --- Осадки -----------------------------------------------------------------------
def _wet(h: dict) -> bool:
    return h["rain"] >= 0.1 and h["prob"] >= 30


def _spans(fc: dict, a: int, b: int) -> list[list[int]]:
    """Когда идут осадки между часами a и b (считая от полуночи сегодня):
    [[начало, конец], …]. Осадки в прогнозе — за час ДО отметки, перерывы до
    двух часов не считаются."""
    out: list[list[int]] = []
    for t in range(a + 1, b + 1):
        h = fc["hours"].get(t)
        if h and _wet(h):
            if out and t - 1 - out[-1][1] <= 2:
                out[-1][1] = t
            else:
                out.append([t - 1, t])
    return out


def _kind(hours: list[dict]) -> str:
    codes = {h["code"] for h in hours}
    if any(c >= 95 for c in codes):
        return "гроза"
    if codes & ICE:
        return "ледяной дождь"
    total, peak = sum(h["rain"] for h in hours), max(h["rain"] for h in hours)
    size = "сильный " if peak >= 4 else "небольшой " if total < 1.5 else ""
    snow = [h for h in hours if h["code"] in SNOW]
    if snow and any(50 < h["code"] < 70 or 80 <= h["code"] <= 82 for h in hours):
        return size + "дождь со снегом"
    return size + ("снег" if snow else "дождь")


def precipitation(fc: dict, a: int, b: int, whole: str) -> tuple[str, bool]:
    """Фраза об осадках между часами a и b («» — их нет) и нужен ли зонт."""
    spans = _spans(fc, a, b)
    if not spans:
        rows = [h for t in range(a + 1, b + 1) if (h := fc["hours"].get(t))]
        if any(h["prob"] >= 50 for h in rows):
            cold = max(h["temp"] for h in rows) <= 1
            return f"возможен {'снег' if cold else 'дождь'}", False
        return "", False
    rows = [h for s, e in spans for t in range(s + 1, e + 1) if (h := fc["hours"].get(t)) and _wet(h)]
    kind = _kind(rows)
    maybe = max(h["prob"] for h in rows) < 55
    s, e = spans[0][0], spans[-1][1]
    if len(spans) > 2 or (len(spans) == 2 and spans[1][0] - spans[0][1] <= 4):
        when, prefix = "", "временами "
    else:
        prefix = ""
        if e - s >= 0.75 * (b - a) and len(spans) == 1 and b - a >= 6:
            when = whole
        elif len(spans) == 2:
            when = f"примерно {_from_to(*spans[0])} и {_from_to(*spans[1])}"
        elif s == a and e >= b:
            when = whole
        elif s == a:
            when = f"примерно до {_hour(e)}"
        elif e >= b:
            when = f"примерно с {_hour(s)}"
        elif e - s == 1:
            when = f"около {_hour(s)}"
        else:
            when = f"примерно {_from_to(s, e)}"
    if maybe:
        prefix = "возможна " if kind == "гроза" else "возможен "
    # ночной дождь зонта не требует, со штормовым ветром зонт бесполезен
    awake = any(7 <= t % 24 <= 22 for x, y in spans for t in range(x, y))
    gust = max(h["gust"] for h in rows)
    umbrella = not maybe and awake and "снег" not in kind and sum(h["rain"] for h in rows) >= 0.5 and gust < GUST_STRONG
    return f"{prefix}{kind} {when}".strip(), umbrella


# --- Небо и ветер -----------------------------------------------------------------
def _sky(rows: list[dict]) -> str:
    """Самое частое небо за эти часы, без осадков (о них — отдельно)."""
    n = Counter("туман" if h["code"] in (45, 48) else "ясно" if h["code"] <= 1
                else "переменная облачность" if h["code"] == 2 else "пасмурно" for h in rows)
    return n.most_common(1)[0][0]


def _wind(rows: list[dict]) -> str:
    g = round(max((h["gust"] for h in rows), default=0))
    if g < GUST_WINDY:
        return ""
    unit = "метра" if g % 10 == 1 and g % 100 != 11 else "метров"
    return f"{'Сильный ветер' if g >= GUST_STRONG else 'Ветрено'}, порывы до {words_gen(g)} {unit} в секунду."


def _up(s: str) -> str:
    return s[:1].upper() + s[1:]


def _rows(fc: dict, a: int, b: int) -> list[dict]:
    return [fc["hours"][t] for t in range(a, b + 1) if t in fc["hours"]]


def _dry(rows: list[dict]) -> str:
    return "без осадков" if min(h["temp"] for h in rows) <= 2 else "без дождя"


# --- Ответы -----------------------------------------------------------------------
def today(fc: dict, where: str = "") -> str:
    """Сейчас и то, что ещё впереди: утром — про день, днём — про вечер,
    вечером — про ночь."""
    from .weather import describe
    now, h = fc["now"], fc["now"]["hour"]
    if 5 <= h < 12 or h < 5:
        end, whole = 24, "до конца дня"
        ahead = _rows(fc, 12, 17)
        t, label = max(r["temp"] for r in ahead), "днём"
        view = ahead
    elif h < 17:
        end, whole = 24, "до конца дня"
        t, label = fc["hours"][21]["temp"], "к вечеру"
        view = _rows(fc, h + 1, 21)
    else:
        end, whole = 31, "до утра"  # до семи утра
        ahead = _rows(fc, max(h + 1, 24), 31)
        t, label = min(r["temp"] for r in ahead), "ночью"
        view = ahead
    left = _rows(fc, h + 1, end)
    sign = min([now["temp"], t]) <= 0 < max(now["temp"], t)

    parts = [f"Сейчас{where} {temp(now['temp'], sign)}"]
    if abs(now["feels"] - now["temp"]) >= FEELS_DIFF:
        parts[0] += f", ощущается как {temp(now['feels'], sign)}. {_up(describe(now['code']))}."
    else:
        parts[0] += f", {describe(now['code'])}."

    diff = t - now["temp"]
    if abs(diff) < 2:
        head = f"{label} примерно так же"
    elif label == "к вечеру":
        head = f"{label} {temp(t, sign)}"
    elif (label == "днём") == (diff > 0):  # днём теплее, ночью холоднее — обычный ход
        head = f"{label} до {temp_gen(t, sign)}"
    else:
        head = f"{label} около {temp_gen(t, sign)}"

    wet_now = now["code"] >= 51
    rain, umbrella = precipitation(fc, h, end, whole)
    if rain:
        parts.append(_up(f"{head}, {rain}."))
    elif wet_now:  # идёт сейчас, но к следующему часу кончится
        parts.append(_up(f"{head}. {'Снег' if now['code'] in SNOW else 'Дождь'} скоро закончится."))
    else:
        sky = _sky(view)
        same = sky == _sky([now]) or label == "ночью"
        parts.append(_up(f"{head}, {'' if same else sky + ', '}{_dry(left)}."))
    parts += [w for w in [_wind(left)] if w]
    if umbrella:
        parts.append("Возьмите зонт.")
    return " ".join(parts)


def day(fc: dict, idx: int, where: str = "") -> str:
    """Завтра (idx 1) или послезавтра (2): день, вечер, осадки, ветер."""
    base = idx * 24
    noon = _rows(fc, base + 12, base + 17)
    t = max(r["temp"] for r in noon)
    eve = fc["hours"][base + 21]["temp"]
    morning = min(r["temp"] for r in _rows(fc, base + 6, base + 9))
    sign = min(t, eve, morning) <= 0 < max(t, eve, morning)

    temps = []
    if morning <= 0 and t - morning >= SAME_DIFF:
        temps.append(f"утром {temp(morning, sign)}")
    temps.append(f"днём около {temp_gen(t, sign)}")
    if abs(eve - t) >= SAME_DIFF:
        temps.append(f"к вечеру {temp(eve, sign)}")

    head = {1: "Завтра", 2: "Послезавтра"}[idx] + where
    if idx == 1:
        d = t - max(r["temp"] for r in _rows(fc, 12, 17))
        if abs(d) >= SAME_DIFF:
            much = "намного " if abs(d) >= 8 else ""
            word = "теплее" if d > 0 else "прохладнее" if t >= 10 else "холоднее"
            head += f" {much}{word}, чем сегодня:"
    out = [f"{head} {', '.join(temps)}."]

    whole = _rows(fc, base + 7, base + 23)
    rain, umbrella = precipitation(fc, base + 7, base + 24, "весь день")
    if rain:
        out.append(_up(rain) + ".")
    elif _spans(fc, base, base + 7):
        night = [h for h in _rows(fc, base + 1, base + 7) if _wet(h)]
        out.append(f"Ночью {_kind(night)}, днём {_sky(_rows(fc, base + 9, base + 18))}, {_dry(whole)}.")
    else:
        out.append(_up(f"{_sky(_rows(fc, base + 9, base + 18))}, {_dry(whole)}."))
    out += [w for w in [_wind(whole)] if w]
    if umbrella:
        out.append("Возьмите зонт.")
    return " ".join(out)


def parse(j: dict) -> dict:
    """Ответ Open-Meteo → {"now": {temp, feels, code, hour}, "hours": {час от
    полуночи сегодня: {temp, feels, code, prob, rain, gust}}}. Время — местное
    для города."""
    now_t = datetime.fromisoformat(j["current"]["time"])
    H = j["hourly"]
    hours = {}
    for i, s in enumerate(H["time"]):
        ts = datetime.fromisoformat(s)
        if H["temperature_2m"][i] is None:
            continue
        prob = H["precipitation_probability"][i]
        hours[(ts.date() - now_t.date()).days * 24 + ts.hour] = {
            "temp": round(H["temperature_2m"][i]), "feels": round(H["apparent_temperature"][i]),
            "code": H["weather_code"][i] or 0, "prob": 100 if prob is None else prob,
            "rain": H["precipitation"][i] or 0.0, "gust": H["wind_gusts_10m"][i] or 0.0}
    c = j["current"]
    return {"now": {"temp": round(c["temperature_2m"]), "feels": round(c["apparent_temperature"]),
                    "code": c["weather_code"], "hour": now_t.hour}, "hours": hours}
