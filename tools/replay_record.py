#!/usr/bin/env python3
"""Переозвучка: TTS-клипы играют из динамика Mac, плата пишет их своим
микрофоном (этап 2, шаг 3).

В клипах оказываются настоящие микрофон INMP441, усиление MIC_SHIFT и
акустика комнаты. Это самый близкий к живому голосу синтетический датасет.
Человек не нужен: поставьте Mac в 0,5–3 м от колонки и оставьте работать.
Монитор порта должен быть закрыт. Хорошо сделать несколько сеансов
с разных мест и с разной громкостью.

Как это работает: плата пишет 3 с (`rec 3000`), Mac в случайный момент
этого отрезка проигрывает клип через afplay, затем скрипт находит фразу по
энергии и вырезает окно 2 с со случайным положением фразы.

Результат: ml/datasets/dataset_replay/<класс>/<класс>.rep-<исходник>.wav. Уже
записанные клипы пропускаются, поэтому сеанс можно прерывать (Ctrl+C)
и продолжать.

  .venv-tts/bin/python tools/replay_record.py -p /dev/cu.usbmodem1101
  .venv-tts/bin/python tools/replay_record.py -p /dev/cu.usbmodem1101 -c time date --per-class 30 --volume 0.3

Первым делом подберите громкость: в строке каждого клипа печатается
громкость речи («речь»). Ориентир — как в ваших записях, примерно 600–2500.
"""

import argparse
import glob
import os
import random
import subprocess
import sys
import threading
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from record_dataset import open_port, record, set_kws  # noqa: E402
from sfera_cfg import RATE, ROOT, active_rms, frame_rms, load_commands, synth_classes, write_wav  # noqa: E402


PLAY_LATENCY = 0.3  # с: запуск afplay + команда rec по Serial


def wav_seconds(path: str) -> float:
    """Длительность по размеру WAV (16 бит, 16 кГц, заголовок 44 байта)."""
    return (os.path.getsize(path) - 44) / 2 / RATE


def find_speech(x: np.ndarray, dur: float, expected: float) -> tuple[int, int] | None:
    """Где в записи фраза длиной dur: отрезок с максимальной энергией рядом
    с ожидаемым началом expected (с от начала записи).

    Поиск только в ±0,3 с от ожидаемого места: в шумной комнате самый громкий
    отрезок записи бывает посторонним звуком. None, если фраза громче
    остальной записи меньше чем на 3 дБ (её не слышно).
    """
    frame = RATE // 50
    r = frame_rms(x, frame) ** 2
    w = max(1, int(round(dur * RATE / frame)))
    if w >= len(r):
        return None
    sums = np.convolve(r, np.ones(w), "valid")
    c = int(round(expected * RATE / frame))
    lo, hi = max(0, c - 15), min(len(sums), c + 16)  # ±0,3 с
    if lo >= hi:
        return None
    k = lo + int(np.argmax(sums[lo:hi]))
    inside = sums[k] / w
    outside = np.concatenate([r[:k], r[k + w:]])
    if len(outside) == 0 or inside < np.median(outside) * 2:
        return None
    tail = RATE // 10  # хвост реверберации
    return k * frame, min(len(x), (k + w) * frame + tail)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", required=True, help="порт платы (pio device list)")
    ap.add_argument("-c", "--classes", nargs="*", help="только эти классы (по умолчанию все)")
    ap.add_argument("--src", default=os.path.join(ROOT, "ml", "synth", "raw"))
    ap.add_argument("--out", default=os.path.join(ROOT, "ml", "datasets", "dataset_replay"))
    ap.add_argument("--per-class", type=int, default=60, help="клипов на класс за сеанс (× weight)")
    ap.add_argument("--volume", type=float, default=0.4, help="громкость afplay (0…1)")
    ap.add_argument("--jitter", type=float, default=0.7,
                    help="случайное уменьшение громкости клипа, доля (0.7 → 30–100 %%): "
                         "разброс как у живой речи с разного расстояния")
    ap.add_argument("--rec-ms", type=int, default=3000)
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--seed", type=int, default=None, help="по умолчанию свой на каждый сеанс")
    args = ap.parse_args()

    cfg = load_commands()
    target = RATE * cfg["window_ms"] // 1000
    margin = RATE // 20
    rnd = random.Random(args.seed if args.seed is not None else time.time())

    jobs = []
    for label, c in synth_classes(cfg, args.classes).items():
        src = sorted(glob.glob(os.path.join(args.src, label, "*.wav")))
        if not src:
            print(f"{label}: нет исходников в {args.src}/{label}, пропускаю")
            continue
        # клипы длиннее окна (медленные варианты) всё равно будут отброшены
        src = [f for f in src if wav_seconds(f) <= target / RATE - 0.25]
        todo = [f for f in src
                if not os.path.exists(os.path.join(args.out, label, f"{label}.rep-{os.path.basename(f)[len(label) + 1:]}"))]
        rnd.shuffle(todo)
        jobs += [(label, f) for f in todo[: args.per_class * c["weight"]]]
    rnd.shuffle(jobs)  # классы вперемешку: условия в комнате меняются равномерно
    if not jobs:
        raise SystemExit("нечего записывать: все исходники уже переозвучены")

    ser = open_port(args.port, args.baud)
    set_kws(ser, False)
    rec_s = args.rec_ms / 1000
    print(f"{len(jobs)} клипов, примерно {len(jobs) * (rec_s + 0.6) / 60:.0f} мин. Ctrl+C — остановить.\n")

    saved = rejected = 0
    levels = []
    try:
        for i, (label, f) in enumerate(jobs, 1):
            dur = wav_seconds(f)
            # afplay начинает звучать примерно через 0,25 с после запуска
            start = rnd.uniform(0.2, max(0.21, rec_s - dur - PLAY_LATENCY - 0.35))
            vol = args.volume * (1 - rnd.uniform(0, args.jitter))

            def play() -> None:
                time.sleep(start)
                subprocess.run(["afplay", "-v", f"{vol:.2f}", f], check=False)

            t = threading.Thread(target=play)
            t.start()
            rate, pcm = record(ser, args.rec_ms)
            t.join()
            x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)

            name = os.path.basename(f)[len(label) + 1:]
            b = find_speech(x, dur, start + PLAY_LATENCY)
            if b is None:
                rejected += 1
                print(f"[{i}/{len(jobs)}] {label:14s} ✗ фраза не слышна — увеличьте --volume или поднесите ближе")
                continue
            if b[1] - b[0] > target - 2 * margin:
                rejected += 1
                print(f"[{i}/{len(jobs)}] {label:14s} ✗ звук длиннее окна ({(b[1] - b[0]) / RATE:.2f} с): эхо или посторонний шум")
                continue
            # Поиск по энергии ошибается на 0,1–0,3 с, если в фразе есть тихие
            # слоги: окно 2 с должно захватить запас вокруг найденной фразы.
            # Если запас не помещается, хотя бы саму фразу с margin.
            for pad in (RATE * 3 // 10, RATE * 15 // 100, margin):
                lo = max(0, b[1] + pad - target)
                hi = min(len(x) - target, b[0] - pad)
                if hi >= lo:
                    break
            if hi < lo:
                rejected += 1
                print(f"[{i}/{len(jobs)}] {label:14s} ✗ фраза у края записи")
                continue
            s = rnd.randint(lo, hi)
            clip = x[s: s + target]
            lvl = active_rms(x[b[0]: b[1]])
            levels.append(lvl)
            peak = int(np.abs(clip).max())
            warn = "  ⚠ перегруз" if peak >= 32000 else ""
            write_wav(os.path.join(args.out, label, f"{label}.rep-{name}"), clip)
            saved += 1
            print(f"[{i}/{len(jobs)}] {label:14s} речь {lvl:5.0f}  пик {peak:5d}{warn}")
    except KeyboardInterrupt:
        print()
    finally:
        set_kws(ser, True)
        ser.close()

    print(f"\nсохранено {saved}, отброшено {rejected} → {args.out}/")
    if levels:
        lo, mid, hi = np.percentile(levels, [10, 50, 90])
        print(f"громкость речи: {lo:.0f} / {mid:.0f} / {hi:.0f} (10/50/90 %). Реальные записи: ~600–2500")


if __name__ == "__main__":
    main()
