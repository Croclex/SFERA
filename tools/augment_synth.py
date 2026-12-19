#!/usr/bin/env python3
"""Превращает чистые TTS-клипы в «записи с INMP441» (этап 2, шаг 2).

Для каждого клипа из ml/synth/raw/<класс>/ случайно применяется:
  1. темп и тон ±10 % (передискретизация);
  2. АЧХ: срез низов 60–250 Гц и верхов 3,8–7,6 кГц (дешёвый динамик или
     микрофон, расстояние);
  3. реверберация комнаты (синтетическая импульсная характеристика,
     RT60 0,15–0,8 с) с вероятностью 80 %;
  4. громкость речи как в ваших реальных записях (берётся из dataset/);
  5. фон: всегда тихий шум комнаты из ml/datasets/dataset/noise (собственный шум
     микрофона), в половине случаев ещё и громкий фон (ТВ, музыка) с
     отношением сигнал/шум 5–30 дБ;
  6. случайное место фразы в окне 2 с.

Для класса noise синтез не нужен: новые клипы получаются смешиванием двух
реальных клипов шума с разной громкостью и сдвигом.

Результат: ml/datasets/dataset_synth/<класс>/<класс>.syn-<исходник>-a<N>.wav — имя
начинается с метки, Edge Impulse проставит класс сам (Infer from filename).
При каждом запуске старые syn-клипы обрабатываемых классов удаляются.

  .venv-tts/bin/python tools/augment_synth.py                 # все классы, по 300
  .venv-tts/bin/python tools/augment_synth.py --per-class 150 -c bt_on
"""

import argparse
import glob
import os
import random
import sys

import numpy as np
from scipy.signal import butter, fftconvolve, resample_poly, sosfilt

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sfera_cfg import (RATE, ROOT, active_rms, load_commands, read_wav,  # noqa: E402
                       speech_bounds, write_wav)

QUIET_PEAK = 2000  # клип шума тише этого пика считается фоном комнаты


def speed(x: np.ndarray, f: float) -> np.ndarray:
    """f > 1 — быстрее и выше."""
    return resample_poly(x, 100, int(round(100 * f))).astype(np.float32)


def eq(x: np.ndarray, rnd: random.Random) -> np.ndarray:
    lo = butter(2, rnd.uniform(60, 250), "highpass", fs=RATE, output="sos")
    hi = butter(4, rnd.uniform(3800, 7600), "lowpass", fs=RATE, output="sos")
    return sosfilt(hi, sosfilt(lo, x)).astype(np.float32)


def reverb(x: np.ndarray, rnd: random.Random) -> np.ndarray:
    rt60 = rnd.uniform(0.15, 0.8)
    drr_db = rnd.uniform(-3, 12)  # прямой звук к отражённому: меньше — дальше от микрофона
    n = int(rt60 * 1.2 * RATE)
    t = np.arange(n) / RATE
    g = np.random.default_rng(rnd.getrandbits(32))
    tail = g.standard_normal(n) * np.exp(-6.9 * t / rt60)
    tail[: RATE // 400] = 0  # первые 2,5 мс — только прямой звук
    tail *= np.sqrt(10 ** (-drr_db / 10) / (np.sum(tail ** 2) + 1e-9))
    h = tail
    h[0] = 1.0
    y = fftconvolve(x, h)[: len(x) + n // 2]
    return y.astype(np.float32)


def loguniform(rnd: random.Random, lo: float, hi: float) -> float:
    return float(np.exp(rnd.uniform(np.log(lo), np.log(hi))))


class Noise:
    def __init__(self, folder: str, target: int) -> None:
        self.quiet, self.loud = [], []
        for f in sorted(glob.glob(os.path.join(folder, "*.wav"))):
            x = read_wav(f)
            if len(x) < target:
                continue
            (self.quiet if np.abs(x).max() <= QUIET_PEAK else self.loud).append(x[:target])
        if not self.quiet:
            raise SystemExit(f"в {folder} нет тихих клипов шума (пик ≤ {QUIET_PEAK})")
        print(f"шум: {len(self.quiet)} тихих, {len(self.loud)} громких клипов из {folder}")

    def background(self, rnd: random.Random, speech_level: float) -> np.ndarray:
        out = rnd.choice(self.quiet).copy()
        if self.loud and rnd.random() < 0.5:
            n = rnd.choice(self.loud)
            snr = rnd.uniform(5, 30)
            out += n * min(1.0, speech_level / (active_rms(n) * 10 ** (snr / 20)))
        return out


def speech_levels(classes: list[str]) -> tuple[float, float]:
    """Диапазон громкости речи (10–90 перцентиль) в реальных записях."""
    lv = []
    for c in classes:
        lv += [active_rms(read_wav(f)) for f in glob.glob(os.path.join(ROOT, "ml", "datasets", "dataset", c, "*.wav"))]
    if len(lv) < 20:
        print("мало реальных записей речи — беру громкость по умолчанию 600–3000")
        return 600.0, 3000.0
    lo, hi = np.percentile(lv, [10, 90])
    print(f"громкость речи в реальных записях: {lo:.0f}–{hi:.0f} (по {len(lv)} клипам)")
    return float(lo), float(hi)


def make_speech(x: np.ndarray, rnd: random.Random, target: int, level: tuple[float, float],
                noise: Noise, crop: bool = False) -> np.ndarray | None:
    x = speed(x, rnd.uniform(0.9, 1.1))
    if rnd.random() < 0.7:
        x = eq(x, rnd)
    if rnd.random() < 0.8:
        x = reverb(x, rnd)
    b = speech_bounds(x, rel_db=-40)
    if b is None:
        return None
    x = x[b[0]: b[1]]
    margin = RATE // 20
    if len(x) > target - 2 * margin:
        if not crop:
            return None
        # длинная фраза (вопрос к серверу): модель слышит её окнами по 2 с —
        # учим на случайном куске длиной в окно
        start = rnd.randint(0, len(x) - (target - 2 * margin))
        x = x[start: start + target - 2 * margin]
    lvl = loguniform(rnd, *level) * rnd.uniform(0.8, 1.25)
    x = x * (lvl / (active_rms(x) + 1e-9))
    out = noise.background(rnd, lvl)
    off = rnd.randint(margin, target - margin - len(x))
    out[off: off + len(x)] += x
    return out


def make_noise(rnd: random.Random, noise: Noise, target: int) -> np.ndarray:
    pool = noise.quiet + noise.loud
    a = rnd.choice(pool) * rnd.uniform(0.5, 1.5)
    b = np.roll(rnd.choice(pool), rnd.randint(0, target)) * rnd.uniform(0.0, 0.8)
    return a + b


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--classes", nargs="*", help="только эти классы (по умолчанию все)")
    ap.add_argument("--src", default=os.path.join(ROOT, "ml", "synth", "raw"))
    ap.add_argument("--out", default=os.path.join(ROOT, "ml", "datasets", "dataset_synth"))
    ap.add_argument("--noise", default=os.path.join(ROOT, "ml", "datasets", "dataset", "noise"))
    ap.add_argument("--per-class", type=int, default=300, help="клипов на класс (× weight из commands.yaml)")
    ap.add_argument("--level-from", nargs="*", default=["privet_sfera", "migni"],
                    help="реальные классы, по которым мерить громкость речи")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--crop-long", action="store_true",
                    help="фразы длиннее окна не пропускать, а брать из них случайный кусок длиной в окно "
                         "(только для unknown: у команды кусок — уже не команда)")
    args = ap.parse_args()

    cfg = load_commands()
    target = RATE * cfg["window_ms"] // 1000
    classes = cfg["classes"]
    if args.classes:
        classes = {k: v for k, v in classes.items() if k in args.classes}
    noise = Noise(args.noise, target)
    level = speech_levels(args.level_from)

    for label, c in classes.items():
        n = args.per_class * c["weight"]
        out_dir = os.path.join(args.out, label)
        for old in glob.glob(os.path.join(out_dir, f"{label}.syn-*.wav")):
            os.remove(old)

        if c["type"] == "noise":
            for k in range(n):
                rnd = random.Random(f"{args.seed}-{label}-{k}")
                write_wav(os.path.join(out_dir, f"{label}.syn-mix-a{k:04d}.wav"), make_noise(rnd, noise, target))
            print(f"{label:16s} {n} клипов (смешивание реального шума)")
            continue

        src = sorted(glob.glob(os.path.join(args.src, label, "*.wav")))
        if not src:
            print(f"{label:16s} ⚠ нет исходников в {args.src}/{label}: запустите synth_tts.py")
            continue
        raw = {f: read_wav(f) for f in src}
        order = []
        made = failed = 0
        k = 0
        while made < n and failed < n:
            if not order:  # каждый исходник используется поровну
                order = src[:]
                random.Random(f"{args.seed}-{label}-{k}").shuffle(order)
            f = order.pop()
            rnd = random.Random(f"{args.seed}-{label}-{k}")
            k += 1
            y = make_speech(raw[f], rnd, target, level, noise, crop=args.crop_long and c["type"] == "negative")
            if y is None:
                failed += 1
                continue
            tag = os.path.basename(f)[len(label) + 1: -4]
            write_wav(os.path.join(out_dir, f"{label}.syn-{tag}-a{made:04d}.wav"), y)
            made += 1
        note = f", пропущено {failed} (длиннее окна)" if failed else ""
        print(f"{label:16s} {made} клипов из {len(src)} исходников{note}")

    print(f"\nготово → {args.out}/")


if __name__ == "__main__":
    main()
