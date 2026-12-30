#!/usr/bin/env python3
"""Сбор ложных срабатываний под ТВ, YouTube, музыку — одной командой.

Включает на плате режим сбора (`collect on`): модель слушает и сохраняет
звук срабатываний, но колонка ни на что не реагирует — без сигналов, записи
фразы, сервера и ответов. Каждые --every минут выгружает пойманные клипы
(плата хранит только последние 64), в конце выключает режим и печатает,
сколько было ложных «Привет, Сфера» при разных порогах (по оценкам модели
на каждом шаге).

  .venv-tts/bin/python tools/collect_triggers.py -p /dev/cu.usbmodem1101 --minutes 25 --out dataset_triggers8
  # гитара, музыка — как фон, а не речь
  .venv-tts/bin/python tools/collect_triggers.py -p PORT --as noise --out dataset_guitar2

Клипы: ml/datasets/<out>/<класс>.trig-<что послышалось>-<время>.wav,
журнал оценок: ml/datasets/<out>/session.log. Ctrl+C — закончить раньше
(режим сбора всё равно выключится, клипы выгрузятся).
"""

import argparse
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dump_triggers import dump  # noqa: E402
from paths import data  # noqa: E402
from record_dataset import open_port  # noqa: E402

WAKE = "privet_sfera"
THRESHOLDS = (0.8, 0.9, 0.95, 0.98)


def send(ser, cmd: str) -> None:
    ser.write(cmd.encode() + b"\n")
    time.sleep(0.3)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", required=True)
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--minutes", type=float, default=25)
    ap.add_argument("--every", type=float, default=5, help="выгружать клипы каждые N минут")
    ap.add_argument("--out", default="dataset_triggers_new", help="папка (имя без пути — в ml/datasets)")
    ap.add_argument("--as", dest="as_label", default="unknown", help="класс клипов: unknown (речь) или noise (фон)")
    args = ap.parse_args()
    out = data(args.out) if os.sep not in args.out else args.out
    os.makedirs(out, exist_ok=True)

    ser = open_port(args.port, args.baud)
    ser.timeout = 0.1
    send(ser, "trig drop")
    send(ser, "collect on")
    send(ser, "dbg on")  # оценки всех классов на каждом шаге — для подсчёта порогов
    ser.reset_input_buffer()

    steps = []  # (время, оценка wake word, самый вероятный класс)
    events = 0
    saved = 0
    t0 = time.time()
    next_dump = t0 + args.every * 60
    buf = b""
    print(f"Сбор {args.minutes:g} мин → {out}/ (класс {args.as_label}). Колонка не отвечает. Ctrl+C — закончить.")
    with open(os.path.join(out, "session.log"), "a", encoding="utf-8") as log:
        try:
            while time.time() - t0 < args.minutes * 60:
                if time.time() >= next_dump:
                    send(ser, "dbg off")  # выгрузка не должна перемешаться с печатью оценок
                    ser.reset_input_buffer()
                    try:
                        saved += dump(ser, out, args.as_label)
                    except TimeoutError as e:  # длинная сессия не должна кончаться из-за одного сбоя
                        print(f"  выгрузка не удалась: {e}", flush=True)
                    print(f"  {(time.time() - t0) / 60:5.1f} мин  сохранено клипов: {saved}", flush=True)
                    send(ser, "collect on")  # плата могла перезагрузиться
                    send(ser, "dbg on")
                    ser.reset_input_buffer()
                    buf = b""
                    next_dump = time.time() + args.every * 60
                buf += ser.read(4096)
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("utf-8", "replace").rstrip()
                    t = time.time() - t0
                    log.write(f"{t:8.2f} {line}\n")
                    if line.startswith("[DBG] dsp") and "|" in line:
                        sc = {k: float(v) for k, v in re.findall(r"(\w+) ([\d.]+)", line.split("|", 1)[1])}
                        if sc:
                            steps.append((t, sc.get(WAKE, 0.0), max(sc, key=sc.get)))
                    elif line.startswith("[COLLECT]"):
                        events += 1
                        print(f"  {t / 60:5.1f} мин  {line[10:]}")
        except KeyboardInterrupt:
            print()
        finally:
            send(ser, "dbg off")
            send(ser, "collect off")
            ser.reset_input_buffer()
            saved += dump(ser, out, args.as_label)
            ser.close()

    minutes = (time.time() - t0) / 60
    print(f"\n{minutes:.1f} мин, событий {events}, клипов сохранено {saved} → {out}/")
    print("Ложных «Привет, Сфера» (пауза 2 с между событиями):")
    for thr in THRESHOLDS:
        n, last = 0, -9.0
        for t, w, best in steps:
            if best == WAKE and w >= thr and t - last >= 2:
                n += 1
                last = t
        print(f"  порог {thr}: {n}")


if __name__ == "__main__":
    main()
