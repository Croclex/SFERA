"""Русские числительные: слова → числа (для разбора фраз) и числа → слова
(для ответов голосом, с согласованием по роду и падежу)."""

import re

# --- Слова → числа --------------------------------------------------------------
# Все падежные формы, которые встречаются во фразах про время: «на пять»,
# «без пяти», «без двадцати пяти», «одну минуту».
_UNITS = {
    0: ["ноль", "нуль", "ноля", "нуля"],
    1: ["один", "одна", "одну", "одно", "одного", "одной", "одним"],
    2: ["два", "две", "двух", "двум"],
    3: ["три", "трех", "трем"],
    4: ["четыре", "четырех", "четырем"],
    5: ["пять", "пяти"],
    6: ["шесть", "шести"],
    7: ["семь", "семи"],
    8: ["восемь", "восьми"],
    9: ["девять", "девяти"],
    10: ["десять", "десяти"],
    11: ["одиннадцать", "одиннадцати"],
    12: ["двенадцать", "двенадцати"],
    13: ["тринадцать", "тринадцати"],
    14: ["четырнадцать", "четырнадцати"],
    15: ["пятнадцать", "пятнадцати"],
    16: ["шестнадцать", "шестнадцати"],
    17: ["семнадцать", "семнадцати"],
    18: ["восемнадцать", "восемнадцати"],
    19: ["девятнадцать", "девятнадцати"],
}
_TENS = {
    20: ["двадцать", "двадцати"],
    30: ["тридцать", "тридцати"],
    40: ["сорок", "сорока"],
    50: ["пятьдесят", "пятидесяти"],
    60: ["шестьдесят", "шестидесяти"],
    70: ["семьдесят", "семидесяти"],
    80: ["восемьдесят", "восьмидесяти"],
    90: ["девяносто", "девяноста"],
}
_HUNDREDS = {
    100: ["сто", "ста"],
    200: ["двести", "двухсот"],
    300: ["триста", "трехсот"],
    400: ["четыреста", "четырехсот"],
    500: ["пятьсот", "пятисот"],
    600: ["шестьсот", "шестисот"],
    700: ["семьсот", "семисот"],
    800: ["восемьсот", "восьмисот"],
    900: ["девятьсот", "девятисот"],
}


def _index(table: dict[int, list[str]]) -> dict[str, int]:
    return {w: n for n, words in table.items() for w in words}


UNIT_WORDS = _index(_UNITS)
TEN_WORDS = _index(_TENS)
HUNDRED_WORDS = _index(_HUNDREDS)

# Порядковые в родительном падеже: «полвосьмого», «четверть девятого»
ORDINAL_GEN = {
    "первого": 1, "второго": 2, "третьего": 3, "четвертого": 4, "пятого": 5, "шестого": 6,
    "седьмого": 7, "восьмого": 8, "девятого": 9, "десятого": 10, "одиннадцатого": 11,
    "двенадцатого": 12,
}


def normalize(text: str) -> str:
    """Нижний регистр, ё → е, пунктуация → пробелы. «7:30» и «7.30» сохраняются."""
    t = text.lower().replace("ё", "е")
    t = re.sub(r"(\d)[:.](\d)", r"\1:\2", t)
    # Whisper medium пишет время через дефис: «19-00», «6-45», «19-0-0» → «19 00»
    t = re.sub(r"(?<=\d)-(?=\d)", " ", t)
    t = re.sub(r"[^\w:\- ]+", " ", t)
    t = re.sub(r"(?<!\d):|:(?!\d)", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def tokens_with_numbers(text: str) -> list:
    """Токены нормализованной фразы, где числительные свёрнуты в int.

    «поставь таймер на двадцать пять минут» → ["поставь", "таймер", "на", 25, "минут"]
    «7:30» → [7, ":", 30]. Подряд идущие самостоятельные числа («семь тридцать»)
    остаются отдельными: 7, 30 — это часы и минуты, а не 37.
    """
    out: list = []
    words = normalize(text).split()
    i = 0
    while i < len(words):
        w = words[i]
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", w)
        if m:
            out += [int(m.group(1)), ":", int(m.group(2))]
            i += 1
            continue
        if w.isdigit():
            out.append(int(w))
            i += 1
            continue
        # составное число словами: [сотни] [десятки] [единицы]
        value, used = 0, 0
        if i + used < len(words) and words[i + used] in HUNDRED_WORDS:
            value += HUNDRED_WORDS[words[i + used]]
            used += 1
        if i + used < len(words) and words[i + used] in TEN_WORDS:
            value += TEN_WORDS[words[i + used]]
            used += 1
            if i + used < len(words) and words[i + used] in UNIT_WORDS and UNIT_WORDS[words[i + used]] not in (0,) \
                    and UNIT_WORDS[words[i + used]] < 10:
                value += UNIT_WORDS[words[i + used]]
                used += 1
        elif i + used < len(words) and words[i + used] in UNIT_WORDS:
            value += UNIT_WORDS[words[i + used]]
            used += 1
        if used:
            out.append(value)
            i += used
        else:
            out.append(w)
            i += 1
    return out


# --- Числа → слова ---------------------------------------------------------------
_UNITS_M = ["ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять", "десять",
            "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать",
            "семнадцать", "восемнадцать", "девятнадцать"]
_TENS_W = {2: "двадцать", 3: "тридцать", 4: "сорок", 5: "пятьдесят", 6: "шестьдесят", 7: "семьдесят",
           8: "восемьдесят", 9: "девяносто"}
_HUND_W = {1: "сто", 2: "двести", 3: "триста", 4: "четыреста", 5: "пятьсот", 6: "шестьсот", 7: "семьсот",
           8: "восемьсот", 9: "девятьсот"}
# женский род: именительный и винительный
_FEM = {"nom": {1: "одна", 2: "две"}, "acc": {1: "одну", 2: "две"}}


def words(n: int, gender: str = "m", case: str = "nom") -> str:
    """Целое число словами. gender: m/f/n; case: nom/acc (для остальных падежей
    фразы строятся так, чтобы они не понадобились)."""
    if n < 0:
        return "минус " + words(-n, gender, case)
    for size, forms in ((10**9, ("миллиард", "миллиарда", "миллиардов")), (10**6, ("миллион", "миллиона", "миллионов"))):
        if n >= size:
            big, rest = divmod(n, size)
            t = forms[0] if big == 1 else f"{words(big)} {plural(big, *forms)}"
            return t if rest == 0 else t + " " + words(rest, gender, case)
    if n >= 1000:
        thousands, rest = divmod(n, 1000)
        t = "тысяча" if thousands == 1 else words(thousands, "f", "nom") + " " + plural(
            thousands, "тысяча", "тысячи", "тысяч")
        return t if rest == 0 else t + " " + words(rest, gender, case)
    parts = []
    h, rest = divmod(n, 100)
    if h:
        parts.append(_HUND_W[h])
    if rest >= 20:
        t, u = divmod(rest, 10)
        parts.append(_TENS_W[t])
        rest = u
        if rest == 0:
            return " ".join(parts)
    if rest or not parts:
        if gender == "f" and rest in (1, 2):
            parts.append(_FEM[case][rest])
        elif gender == "n" and rest == 1:
            parts.append("одно")
        else:
            parts.append(_UNITS_M[rest])
    return " ".join(parts)


_GEN_YO = {3: "трёх", 4: "четырёх"}  # в таблице разбора «ё» заменена на «е»


def words_gen(n: int) -> str:
    """Родительный падеж, 0–199: «двадцати шести», «трёх», «сорока одного»."""
    if n < 0:
        return "минус " + words_gen(-n)
    if n >= 100:
        return "ста" + (" " + words_gen(n - 100) if n > 100 else "")
    if n < 20:
        return {0: "нуля", 1: "одного", **_GEN_YO}.get(n) or (_UNITS[n][2] if n == 2 else _UNITS[n][1])
    t, u = divmod(n, 10)
    return _TENS[t * 10][1] + (" " + words_gen(u) if u else "")


def plural(n: int, one: str, few: str, many: str) -> str:
    """Форма слова после числа: 1 минута, 2 минуты, 5 минут."""
    n = abs(n)
    if 11 <= n % 100 <= 14:
        return many
    return {1: one, 2: few, 3: few, 4: few}.get(n % 10, many)


def with_unit(n: int, one: str, few: str, many: str, gender: str = "m", case: str = "nom") -> str:
    """«двадцать одна минута», «одну секунду» (case=acc), «пять градусов»."""
    return f"{words(n, gender, case)} {plural(n, one, few, many)}"


def digits_to_words(text: str) -> str:
    """Цифры в тексте → слова (для синтеза свободных ответов LLM: Silero цифры
    не читает). Род и падеж не угадываются — мужской, именительный."""
    def repl(m: re.Match) -> str:
        s = m.group(0)
        if "," in s or "." in s:
            a, b = re.split(r"[,.]", s)
            return f"{words(int(a))} и {words(int(b))}"
        return words(int(s))
    text = re.sub(r"(?<=\d)\s+(?=\d{3}\b)", "", text)  # «10 000» → «10000»
    return re.sub(r"\d+(?:[,.]\d+)?", repl, text)
