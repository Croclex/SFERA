#!/usr/bin/env python3
"""Размножает пойманные ложные срабатывания для дообучения.

19 клипов среди ~200 unknown почти не влияют на модель. Скрипт делает из
каждого клипа несколько вариантов: громкость ×0.6 / ×1.5 и сдвиг на
±250/500 мс (освободившееся место заполняется тихим шумом из ml/datasets/dataset/noise).
Результат по 2 с, в папке --out, с тем же префиксом класса в имени.

  ~/.platformio/penv/bin/python tools/augment_triggers.py ml/datasets/dataset_triggers --out ml/datasets/dataset_triggers_aug
"""

import argparse
import array
import glob
import os
import random
import sys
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


def clip16(x: float) -> int:
    return max(-32768, min(32767, int(x)))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder")
    ap.add_argument("--out", default=data("dataset_triggers_aug"))
    ap.add_argument("--noise", default=data("dataset", "noise"))
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    random.seed(args.seed)

    target = 2 * RATE
    noise = [s for s in (read(f) for f in sorted(glob.glob(os.path.join(args.noise, "*.wav"))))
             if len(s) >= target and max(abs(x) for x in s) <= 2000]
    if not noise:
        raise SystemExit("нет тихого шума в " + args.noise)

    os.makedirs(args.out, exist_ok=True)
    made = 0
    for path in sorted(glob.glob(os.path.join(args.folder, "*.wav"))):
        src = read(path)[:target]
        base = os.path.basename(path)[:-4]
        variants = {
            "g06": (0.6, 0),
            "g15": (1.5, 0),
            "sL": (1.0, -RATE // 4),
            "sR": (1.0, RATE // 4),
            "sLL": (1.0, -RATE // 2),
            "sRR": (1.0, RATE // 2),
        }
        for tag, (gain, shift) in variants.items():
            bg = random.choice(noise)
            out = array.array("h", bg[:target])
            for i in range(target):
                j = i - shift
                if 0 <= j < len(src):
                    out[i] = clip16(src[j] * gain)
            write(os.path.join(args.out, f"{base}-{tag}.wav"), out)
            made += 1
    print(f"создано {made} клипов → {args.out}/")


if __name__ == "__main__":
    main()
