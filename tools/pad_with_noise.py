#!/usr/bin/env python3
"""Дополняет короткие клипы до длины окна модели реальным шумом комнаты.

Если дополнять клипы нулями (Zero-pad в Edge Impulse), модель учит ложный
признак «в конце цифровая тишина», которого в живом звуке не бывает.
Скрипт кладёт каждый короткий клип в случайное место 2-секундного отрезка
тихого шума из ml/datasets/dataset/noise (с плавными стыками 10 мс). Из одного исходного
клипа получается --variants вариантов с разными сдвигами. Исходник
переносится в dataset/_short/.

  ~/.platformio/penv/bin/python tools/pad_with_noise.py ml/datasets/dataset/privet_sfera
"""

import argparse
import array
import glob
import os
import sys
import random
import shutil
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from paths import data  # noqa: E402

RATE = 16000


def read(path: str) -> array.array:
    with wave.open(path) as w:
        return array.array("h", w.readframes(w.getnframes()))


def write(path: str, samples: array.array) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", help="папка класса с короткими клипами")
    ap.add_argument("--noise", default=data("dataset", "noise"), help="откуда брать шум")
    ap.add_argument("--quiet-peak", type=int, default=2000, help="макс. пик клипа шума, чтобы считать его фоном")
    ap.add_argument("--ms", type=int, default=2000, help="длина результата")
    ap.add_argument("--variants", type=int, default=2)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    random.seed(args.seed)
    target = RATE * args.ms // 1000
    fade = RATE // 100  # 10 мс

    backgrounds = []
    for f in sorted(glob.glob(os.path.join(args.noise, "*.wav"))):
        s = read(f)
        if len(s) >= target and max(abs(x) for x in s) <= args.quiet_peak:
            backgrounds.append(s)
    if not backgrounds:
        raise SystemExit("нет подходящих клипов тихого шума")

    short_dir = os.path.join(os.path.dirname(os.path.normpath(args.folder)), "_short")
    os.makedirs(short_dir, exist_ok=True)

    made = 0
    for path in sorted(glob.glob(os.path.join(args.folder, "*.wav"))):
        clip = read(path)
        if len(clip) >= target:
            continue
        name = os.path.basename(path)[:-4]
        for v in range(args.variants):
            out = array.array("h", random.choice(backgrounds)[:target])
            off = random.randint(0, target - len(clip))
            for i, x in enumerate(clip):
                # плавный переход на краях вставки
                k = min(1.0, i / fade, (len(clip) - 1 - i) / fade)
                j = off + i
                out[j] = int(x * k + out[j] * (1 - k))
            write(os.path.join(args.folder, f"{name}-n{v}.wav"), out)
            made += 1
        shutil.move(path, os.path.join(short_dir, os.path.basename(path)))

    print(f"фонов: {len(backgrounds)}, создано клипов: {made}, исходники → {short_dir}/")


if __name__ == "__main__":
    main()
