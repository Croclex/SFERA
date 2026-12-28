#!/usr/bin/env python3
"""Банк голосовых фрагментов колонки для flash (этап 4).

Синтезирует голосом Silero v5_6_ru:
  - готовые фразы из раздела voice в commands.yaml;
  - часы «N час/часа/часов» (h00…h23) и минуты «N минута/минуты/минут»
    (m01…m59, m00 = «ровно»), секунды (s01…s59) — остаток таймера;
  - дни недели (wd1 = понедельник … wd7 = воскресенье), числа месяца
    «первое … тридцать первое» (d01…d31), месяцы в родительном падеже
    (mon01 = января … mon12 = декабря);
  - градусы «N градус/градуса/градусов» (t00…t50) — погода без сервера;
  - цифры n0…n9 — ими колонка называет пароль сети для настройки.

Из фрагментов прошивка собирает «Сейчас | четырнадцать часов | двадцать пять
минут» и «Сегодня | понедельник | тридцатое | ноября».

Результат: data/v/<id>.ul — G.711 µ-law 16 кГц, моно, без заголовка: байт на
отсчёт, вдвое меньше PCM (раскодирует прошивка, src/mulaw.h).
Громкость выровнена. Папка data/ — образ файловой системы LittleFS:
  pio run -e uart -t uploadfs

  .venv-tts/bin/python tools/build_voice.py
  .venv-tts/bin/python tools/build_voice.py --speaker baya   # другой голос
"""

import argparse
import glob
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(1, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
from sfera_cfg import RATE, ROOT, active_rms, load_commands, speech_bounds  # noqa: E402
from sfera_server.mulaw import encode  # noqa: E402
from synth_tts import CACHE, download, to_16k  # noqa: E402

# Голос колонки — та же модель, что у сервера (server/sfera_server/tts.py).
# Датасет (synth_tts.py) остаётся на v4_ru: в ней есть случайные голоса.
VOICE_URL = "https://models.silero.ai/models/tts/ru/v5_6_ru.pt"

UNITS = ["ноль", "одна", "две", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять", "десять",
         "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать",
         "семнадцать", "восемнадцать", "девятнадцать"]
TENS = {2: "двадцать", 3: "тридцать", 4: "сорок", 5: "пятьдесят"}

ORD_UNITS = ["", "первое", "второе", "третье", "четвёртое", "пятое", "шестое", "седьмое", "восьмое",
             "девятое", "десятое", "одиннадцатое", "двенадцатое", "тринадцатое", "четырнадцатое",
             "пятнадцатое", "шестнадцатое", "семнадцатое", "восемнадцатое", "девятнадцатое"]
ORD_TENS = {20: "двадцатое", 30: "тридцатое"}

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
          "октября", "ноября", "декабря"]


def number(n: int, feminine: bool) -> str:
    """Число 0…59 словами. feminine: «одна/две» (минуты), иначе «один/два» (часы)."""
    def unit(k: int) -> str:
        if not feminine and k == 1:
            return "один"
        if not feminine and k == 2:
            return "два"
        return UNITS[k]
    if n < 20:
        return unit(n)
    t, u = divmod(n, 10)
    return TENS[t] + ("" if u == 0 else " " + unit(u))


def plural(n: int, one: str, few: str, many: str) -> str:
    if 11 <= n % 100 <= 14:
        return many
    return {1: one, 2: few, 3: few, 4: few}.get(n % 10, many)


def ordinal(d: int) -> str:
    if d < 20:
        return ORD_UNITS[d]
    t, u = divmod(d, 10)
    if u == 0:
        return ORD_TENS[d]
    return TENS[t] + " " + ORD_UNITS[u]


def fragments(cfg: dict) -> dict[str, str]:
    out = dict(cfg.get("voice", {}).get("phrases", {}))
    for h in range(24):
        out[f"h{h:02d}"] = f"{number(h, False)} {plural(h, 'час', 'часа', 'часов')}"
    out["m00"] = "ровно"
    for m in range(1, 60):
        out[f"m{m:02d}"] = f"{number(m, True)} {plural(m, 'минута', 'минуты', 'минут')}"
        out[f"s{m:02d}"] = f"{number(m, True)} {plural(m, 'секунда', 'секунды', 'секунд')}"
    for i, w in enumerate(WEEKDAYS, 1):
        out[f"wd{i}"] = w
    for d in range(1, 32):
        out[f"d{d:02d}"] = ordinal(d)
    for i, mo in enumerate(MONTHS, 1):
        out[f"mon{i:02d}"] = mo
    for n in range(51):
        out[f"t{n:02d}"] = f"{number(n, False)} {plural(n, 'градус', 'градуса', 'градусов')}"
    for n in range(10):
        out[f"n{n}"] = number(n, False)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--speaker", help="голос Silero (по умолчанию из commands.yaml)")
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "v"))
    ap.add_argument("--level", type=float, default=5000, help="громкость речи (RMS по громким кадрам)")
    ap.add_argument("--list", action="store_true", help="только показать тексты фрагментов")
    args = ap.parse_args()

    cfg = load_commands()
    speaker = args.speaker or cfg.get("voice", {}).get("speaker", "xenia")
    frags = fragments(cfg)
    if args.list:
        for k, v in frags.items():
            print(f"{k:18s} {v}")
        return

    import torch
    model = torch.package.PackageImporter(
        download(VOICE_URL, os.path.join(CACHE, "silero_v5_6_ru.pt"))).load_pickle("tts_models", "model")

    os.makedirs(args.out, exist_ok=True)
    for ext in ("ul", "pcm"):  # pcm — от прежних версий
        for old in glob.glob(os.path.join(args.out, f"*.{ext}")):
            os.remove(old)

    total = 0
    pad = RATE * 40 // 1000  # 40 мс тишины по краям: паузы между фрагментами
    for fid, text in frags.items():
        audio = model.apply_tts(text=text, speaker=speaker, sample_rate=48000, put_accent=True, put_yo=True)
        x = to_16k(audio.numpy() * 32767, 48000)
        b = speech_bounds(x, rel_db=-40)
        x = x[b[0]: b[1]]
        x = x * (args.level / (active_rms(x) + 1e-9))
        peak = np.abs(x).max()
        if peak > 30000:  # громкие согласные не должны клиппировать
            x *= 30000 / peak
        # плавные края 5 мс, чтобы стык фрагментов не щёлкал
        f = RATE // 200
        ramp = np.linspace(0, 1, f)
        x[:f] *= ramp
        x[-f:] *= ramp[::-1]
        x = np.concatenate([np.zeros(pad), x, np.zeros(pad)])
        ulaw = encode(np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes())
        with open(os.path.join(args.out, f"{fid}.ul"), "wb") as fh:
            fh.write(ulaw)
        total += len(ulaw)

    print(f"голос {speaker}: {len(frags)} фрагментов, {total / 1024 / 1024:.1f} МБ, "
          f"{total / RATE:.0f} с звука → {args.out}/")


if __name__ == "__main__":
    main()
