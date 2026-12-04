#!/usr/bin/env python3
"""Проверка модели Edge Impulse на плате в обход микрофона.

Отправляет WAV-клипы на плату (`cls <байт>` + PCM) и печатает оценки модели.
Метка клипа берётся из имени файла (privet_sfera.xxx.wav → privet_sfera),
в конце — точность по каждому классу.

  ~/.platformio/penv/bin/python tools/test_model.py -p /dev/cu.usbmodem1101 ml/datasets/dataset_live/*/*.wav
  ~/.platformio/penv/bin/python tools/test_model.py -p PORT --window-ms 2000 ml/datasets/dataset_live/privet_sfera/*.wav
"""

import argparse
import array
import collections
import os
import sys
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from record_dataset import open_port, read_line  # noqa: E402


def classify(ser, pcm: bytes, attempts: int = 3) -> dict:
    for attempt in range(attempts):
        try:
            return classify_once(ser, pcm)
        except RuntimeError as e:
            if "получено" not in str(e) or attempt == attempts - 1:
                raise
            time.sleep(0.5)  # часть данных потерялась в USB — повторяем
    raise AssertionError


def classify_once(ser, pcm: bytes) -> dict:
    ser.reset_input_buffer()
    ser.write(f"cls {len(pcm)}\n".encode())
    ser.flush()
    time.sleep(0.8)  # даём плате остановить потоковое распознавание
    # Кусками: у USB Serial/JTAG нет управления потоком, большой буфер переполняется
    for i in range(0, len(pcm), 2048):
        ser.write(pcm[i : i + 2048])
        ser.flush()
        time.sleep(0.015)
    deadline = time.time() + 10
    while True:
        line = read_line(ser, deadline)
        if line.startswith(b"#CLS ERR"):
            raise RuntimeError(line.decode(errors="replace"))
        if line.startswith(b"#CLS "):
            return {k: float(v) for k, v in (p.split("=") for p in line.decode().split()[1:])}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", required=True)
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--window-ms", type=int, default=2000, help="окно модели (клип дополняется тишиной)")
    ap.add_argument("files", nargs="+")
    args = ap.parse_args()

    window = 16000 * args.window_ms // 1000
    ser = open_port(args.port, args.baud)
    stats = collections.defaultdict(lambda: [0, 0, 0.0])  # верно, всего, сумма оценки своего класса

    for path in args.files:
        with wave.open(path) as w:
            if w.getframerate() != 16000 or w.getsampwidth() != 2 or w.getnchannels() != 1:
                print(f"пропуск {path}: нужен WAV 16 кГц, моно, 16 бит")
                continue
            samples = array.array("h", w.readframes(w.getnframes()))
        samples = samples[:window]
        samples.extend([0] * (window - len(samples)))

        scores = classify(ser, samples.tobytes())
        label = os.path.basename(path).split(".")[0]
        best = max(scores, key=scores.get)
        st = stats[label]
        st[1] += 1
        st[0] += best == label
        st[2] += scores.get(label, 0.0)
        mark = "✓" if best == label else "✗"
        pretty = "  ".join(f"{k} {v:.2f}" for k, v in scores.items())
        print(f"{mark} {os.path.basename(path):48s} {pretty}")

    ser.close()
    print("\nИтог по классам:")
    for label, (ok, total, s) in sorted(stats.items()):
        print(f"  {label:14s} точность {ok}/{total} ({100 * ok / total:.0f}%), средняя оценка своего класса {s / total:.2f}")


if __name__ == "__main__":
    main()
