#!/usr/bin/env python3
"""Живая проверка: слышит ли колонка «Стоп», пока сама говорит.

Сейчас всё, что модель узнала во время звука колонки, отбрасывается
(«проигнорировано: играет звук»), но в лог попадает с меткой и
уверенностью. По этому логу и считаем — прошивку менять не нужно.

Раунды (колонка на кабеле, ответы просим через `ask`):
  1. «тишина», AEC вкл — колонка говорит, вы молчите: какие команды ей
     чудятся в собственном голосе;
  2. «стоп», AEC вкл — на каждый ответ по подсказке скажите «Стоп»;
  3. «стоп», AEC выкл — то же без подавления эха.

    python3 tools/stop_over_sound_test.py [--port …] [--vol 10] [--n 8]
"""
import argparse
import random
import re
import time
from collections import Counter

import serial

QUESTIONS = [
    "Расскажи подробно, в трёх-четырёх предложениях, как устроена Солнечная система",
    "Расскажи подробно, в трёх-четырёх предложениях, как пекут хлеб",
    "Расскажи подробно, в трёх-четырёх предложениях, почему небо голубое",
    "Расскажи подробно, в трёх-четырёх предложениях, как работает холодильник",
    "Расскажи подробно, в трёх-четырёх предложениях, историю шахмат",
    "Расскажи подробно, в трёх-четырёх предложениях, как растут деревья",
    "Расскажи подробно, в трёх-четырёх предложениях, как устроен вулкан",
    "Расскажи подробно, в трёх-четырёх предложениях, как летают самолёты",
    "Расскажи подробно, в трёх-четырёх предложениях, откуда берутся облака",
    "Расскажи подробно, в трёх-четырёх предложениях, как устроен компас",
    "Расскажи подробно, в трёх-четырёх предложениях, как живут пчёлы",
    "Расскажи подробно, в трёх-четырёх предложениях, как делают сыр",
]

ap = argparse.ArgumentParser()
ap.add_argument("--port", default="/dev/cu.usbmodem5A4E1133661")
ap.add_argument("--vol", type=int, default=10)
ap.add_argument("--n", type=int, default=8, help="ответов в раундах «стоп»")
ap.add_argument("--quiet-n", type=int, default=5, help="ответов в раунде «тишина»")
ap.add_argument("--interrupt", action="store_true",
                help="проверка перебивания: раунды «Стоп» и «Привет, Сфера» с AEC (прошивка с перебиванием)")
args = ap.parse_args()

p = serial.Serial(args.port, 921600, timeout=0.2)
log = open(time.strftime("ml/exports/stop_live_%Y%m%d_%H%M%S.log"), "w")
IGNORED = re.compile(r"\[ASR\] '(\w+)' ([\d.]+) проигнорировано: играет звук")
# Прошивка с перебиванием (AEC вкл): «Стоп» и wake word выполняются
INTERRUPT = re.compile(r"\[ASR\] (?:«Стоп»|wake word) ([\d.]+) поверх звука колонки")
ANSWER = re.compile(r"\[SRV\] .*: «.*» → \w+")


def lines(secs):
    end = time.time() + secs
    while time.time() < end:
        line = p.readline().decode(errors="replace").rstrip()
        if line:
            log.write(f"{time.time():.1f} {line}\n")
            log.flush()
            yield line


def drain(secs):
    for _ in lines(secs):
        pass


VOICE_KB = re.compile(r"голос ответа (\d+) КБ( µ-law)?")
# 16 кГц: µ-law (через интернет) — 16 КБ в секунду звука, PCM (дома) — 32
KBPS = {True: 16, False: 32}


def one_reply(q, cue, word="Стоп"):
    """Попросить ответ; cue — подсказать сказать «Стоп». Вернуть события во
    время звука. Конец ответа — по размеру голоса (строка «голос ответа N КБ»)."""
    send(f"ask {q}")
    events, started, ends, cued = [], None, None, False
    deadline = time.time() + 90
    when = random.uniform(1.5, 4.0)
    while time.time() < deadline and (ends is None or time.time() < ends):
        for line in lines(0.3):
            if started is None and ANSWER.search(line):
                started = time.time()
            m = VOICE_KB.search(line)
            if m and started:
                ends = started + int(m.group(1)) / KBPS[bool(m.group(2))] + 1.5
            m = IGNORED.search(line)
            if m:
                events.append((m.group(1), float(m.group(2)), started and time.time() - started))
            m = INTERRUPT.search(line)
            if m:
                label = "stop" if "«Стоп»" in line else "privet_sfera"
                events.append((label, float(m.group(1)), started and time.time() - started))
                print(f"   колонка перебита: {label} {m.group(1)}", flush=True)
                ends = time.time() + (6 if label == "privet_sfera" else 1.5)  # wake — дать окну слушания кончиться
        if started is None and time.time() > deadline - 75:
            break  # ответа нет 15 с
        if cue and started and not cued and time.time() - started > when:
            print(f"   >>> СКАЖИТЕ «{word.upper()}» <<<", flush=True)
            log.write(f"{time.time():.1f} === CUE стоп\n")
            cued = True
    drain(2)
    return events, started


def send(cmd):
    p.write((cmd + "\n").encode())


def run_round(name, aec, n, cue, word="Стоп"):
    send(f"aec {aec}")
    drain(1)
    print(f"\n=== Раунд «{name}» (AEC {'вкл' if aec == 'on' else 'выкл'}): {n} ответов. " +
          (f"По подсказке скажите «{word}» обычным голосом, один раз." if cue else "Молчите, просто слушайте.") +
          " ===", flush=True)
    drain(3)
    qs = random.sample(QUESTIONS, n)
    res = []
    for i, q in enumerate(qs, 1):
        print(f"  ответ {i}/{n}…", flush=True)
        events, started = one_reply(q, cue, word)
        if started is None:
            print("   (ответа не было — пропускаю)", flush=True)
        heard = [e for e in events if e[0] == "stop"]
        other = [e for e in events if e[0] != "stop"]
        print(f"   услышала: {', '.join(f'{l} {c:.2f}' for l, c, _ in events) or '—'}", flush=True)
        res.append((started is not None, heard, other))
    return res


print("Готовлю колонку…", flush=True)
drain(2)
send(f"vol {args.vol}")
drain(1)
send("radio stop")
drain(1)
if args.interrupt:
    rounds = {
        "тишина": run_round("тишина", "on", args.quiet_n, cue=False),
        "стоп, AEC вкл": run_round("стоп", "on", args.n, cue=True),
        "wake, AEC вкл": run_round("Привет, Сфера", "on", args.n, cue=True, word="Привет, Сфера"),
    }
else:
    rounds = {
        "тишина": run_round("тишина", "on", args.quiet_n, cue=False),
        "стоп, AEC вкл": run_round("стоп", "on", args.n, cue=True),
        "стоп, AEC выкл": run_round("стоп", "off", args.n, cue=True),
    }
send("aec on")
drain(1)

print("\n=== Итог ===")
for name, res in rounds.items():
    ok = [r for r in res if r[0]]
    target = "privet_sfera" if name.startswith("wake") else "stop"
    stops = sum(1 for r in ok if any(e[0] == target for e in r[1] + r[2]))
    other = Counter(l for r in ok for l, _, _ in r[1] + r[2] if l != ("privet_sfera" if name.startswith("wake") else "stop"))
    false_stop = sum(len(r[1]) for r in ok) if name == "тишина" else 0
    line = f"{name}: ответов {len(ok)}"
    if name != "тишина":
        line += f", {'wake word' if target != 'stop' else '«Стоп»'} услышан в {stops}"
    else:
        line += f", ложных «Стоп» {false_stop}"
    line += f"; другие события: {dict(other) or 'нет'}"
    print(line)
print(f"\nAEC снова включён. Лог: {log.name}")
log.close()
