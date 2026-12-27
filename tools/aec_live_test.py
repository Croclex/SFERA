#!/usr/bin/env python3
"""Живая проверка подавления эха: wake word поверх радио с AEC и без.

Колонка на кабеле, радио уже играет. Скрипт ставит громкость, включает AEC,
даёт ROUND секунд на N фраз «Привет, Сфера», потом выключает AEC и повторяет.
В конце — сколько раз колонка услышала wake word в каждом раунде и сколько
ложных срабатываний было в тишине между фразами (их не отличить от
настоящих — смотрите время). Лог целиком — в ml/exports/aec_live_<время>.log.

    python3 tools/aec_live_test.py [--port …] [--vol 13] [--round 150] [--n 10]
"""
import argparse
import re
import sys
import time

import serial

ap = argparse.ArgumentParser()
ap.add_argument("--port", default="/dev/cu.usbmodem5A4E1133661")
ap.add_argument("--vol", type=int, default=13)
ap.add_argument("--round", type=int, default=150, help="секунд на раунд")
ap.add_argument("--n", type=int, default=10, help="сколько раз сказать wake word")
args = ap.parse_args()

p = serial.Serial(args.port, 921600, timeout=0.2)
log = open(time.strftime("ml/exports/aec_live_%Y%m%d_%H%M%S.log"), "w")
WAKE = re.compile(r"\[ASR\] wake word '(\w+)' ([\d.]+)")
SKIP = re.compile(r"\[ASR\] '(\w+)' ([\d.]+).*проигнорировано")


def send(cmd):
    p.write((cmd + "\n").encode())


def read_for(secs, on_line=None):
    end = time.time() + secs
    while time.time() < end:
        line = p.readline().decode(errors="replace").rstrip()
        if not line:
            continue
        log.write(f"{time.time():.1f} {line}\n")
        if on_line:
            on_line(line)


def radio_playing():
    state = []
    send("radio")
    read_for(1.5, lambda l: state.append(l) if l.startswith("[RADIO]") else None)
    return any("играет" in l or "«" in l and "выключено" not in l for l in state)


def run_round(name, aec_cmd):
    send(aec_cmd)
    read_for(1)
    hits, other = [], []

    def on_line(line):
        m = WAKE.search(line)
        if m:
            hits.append((time.time() - t0, m.group(2)))
            print(f"  {time.time() - t0:5.0f} с  услышала wake word ({m.group(2)})", flush=True)
        elif "[ASR]" in line and ("проигнорировано" in line or "→" in line):
            other.append(line)

    print(f"\n=== Раунд «{name}»: {args.round} с. Скажите «Привет, Сфера» {args.n} раз, "
          f"с паузой ~{args.round // args.n} с, обычным голосом, с вашего обычного места ===", flush=True)
    for i in (3, 2, 1):
        print(f"  {i}…", flush=True)
        read_for(1)
    print("  ГОВОРИТЕ", flush=True)
    t0 = time.time()
    end = t0 + args.round
    last_tick = 0
    while time.time() < end:
        read_for(1, on_line)
        left = int(end - time.time())
        if left // 30 != last_tick and left > 0:
            last_tick = left // 30
            print(f"  осталось {left} с, услышано {len(hits)}", flush=True)
    return hits, other


print("Готовлю колонку…", flush=True)
read_for(2)
send(f"vol {args.vol}")
read_for(1)
if not radio_playing():
    print("Радио не играет. Скажите «Привет, Сфера, включи радио» — жду до 60 с…", flush=True)
    for _ in range(30):
        read_for(1)
        if radio_playing():
            break
    else:
        sys.exit("Радио так и не включилось — выход.")
print("Радио играет.", flush=True)

res = {}
res["с AEC"] = run_round("с AEC", "aec on")
res["без AEC"] = run_round("без AEC", "aec off")
send("aec on")
read_for(1)

print("\n=== Итог ===")
for name, (hits, other) in res.items():
    conf = ", ".join(c for _, c in hits)
    print(f"{name}: услышала {len(hits)} из {args.n}  ({conf})")
print(f"\nAEC снова включён. Лог: {log.name}")
log.close()
