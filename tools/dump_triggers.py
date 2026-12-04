#!/usr/bin/env python3
"""Выгрузка звука последних срабатываний колонки (сбор ложных срабатываний).

Плата хранит окно модели (2 с) для последних 16 срабатываний. Скрипт
забирает их командой `trig clear` и сохраняет в WAV.

Как собрать ложные срабатывания:
  1. Включите фон (ТВ, музыку), на который колонка срабатывает сама, и
     НИЧЕГО НЕ ГОВОРИТЕ 5–10 минут. Монитор должен быть закрыт.
  2. Выгрузите их как unknown:
       ~/.platformio/penv/bin/python tools/dump_triggers.py -p /dev/cu.usbmodem1101 --as unknown
     Файлы ляжут в ml/datasets/dataset_triggers/unknown.trig-<метка>-<время>.wav.
  3. Загрузите ml/datasets/dataset_triggers/ в Edge Impulse и переобучите модель.

Без --as файлы называются trig-<метка>-<оценка>-<время>.wav: прослушайте и
разложите сами.
"""

import argparse
import datetime
import os
import sys
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from paths import data  # noqa: E402
from record_dataset import open_port, read_line  # noqa: E402


def dump(ser, out: str, as_label: str | None, keep: bool = False) -> int:
    """Выгрузить с платы сохранённые срабатывания в out/. Порт уже открыт.
    Возвращает число клипов. keep=False — очистить их на плате."""
    os.makedirs(out, exist_ok=True)
    ser.write(b"trig\n" if keep else b"trig clear\n")
    saved = 0
    deadline = time.time() + 30
    while True:
        line = read_line(ser, deadline)
        if line == b"#TRGEND":
            break
        if not line.startswith(b"#TRG "):
            continue
        _, label, conf, ms, nbytes = line.decode().split()
        nbytes = int(nbytes)
        pcm = b""
        while len(pcm) < nbytes:
            if time.time() > deadline:
                raise TimeoutError("данные пришли не полностью")
            pcm += ser.read(nbytes - len(pcm))
        deadline = time.time() + 15  # следующий клип

        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        if as_label:
            name = f"{as_label}.trig-{label}-{stamp}-{ms}.wav"
        else:
            name = f"trig-{label}-{conf}-{stamp}-{ms}.wav"
        with wave.open(os.path.join(out, name), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm)
        saved += 1
        print(f"  {name}  ({label} {conf})")
    return saved


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", required=True)
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--out", default=data("dataset_triggers"))
    ap.add_argument("--as", dest="as_label", help="сохранить все как этот класс (например unknown)")
    ap.add_argument("--keep", action="store_true", help="не очищать срабатывания на плате")
    args = ap.parse_args()

    ser = open_port(args.port, args.baud)
    saved = dump(ser, args.out, args.as_label, args.keep)
    ser.close()
    print(f"Сохранено срабатываний: {saved} → {args.out}/")


if __name__ == "__main__":
    main()
