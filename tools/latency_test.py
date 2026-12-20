#!/usr/bin/env python3
"""Живая проверка скорости ответа: сколько уходит на отправку фразы и сервер.

Скрипт подсказывает вопросы, а из лога платы берёт строки
  [SRV] ответ через 1845 мс после фразы (из них решение платы 800 мс), …
  [SRV]   запрос … отправка 66 КБ и сеть ~95 мс, сервер 1750 мс (распознавание 783, …, LLM 967, …)
и сводит: сеть (отправка фразы), распознавание, LLM, итог до ответа.
Сеть > 1 с — заминка Wi-Fi (см. tools/wifi_check.py).

    python3 tools/latency_test.py [--port …] [--n 10] [--label «у роутера»]
"""
import argparse
import re
import time

import serial

PHRASES = [
    "сколько будет семь на восемь",
    "сколько дней в високосном году",
    "сколько будет сто минус сорок",
    "сколько минут в сутках",
    "сколько будет девять на девять",
    "сколько ног у паука",
    "сколько будет шесть на двенадцать",
    "сколько месяцев в году",
    "сколько будет двадцать на тридцать",
    "сколько секунд в часе",
]

ap = argparse.ArgumentParser()
ap.add_argument("--port", default="/dev/cu.usbmodem5A4E1133661")
ap.add_argument("--n", type=int, default=10)
ap.add_argument("--label", default="")
args = ap.parse_args()

p = serial.Serial(args.port, 921600, timeout=0.2)
log = open(time.strftime("ml/exports/latency_%Y%m%d_%H%M%S.log"), "w")
# «после фразы» — от конца записи; решение платы в эту сумму входит (в прошивках
# до v0.0.16 включительно время считалось от решения и в строке его нет)
TOTAL = re.compile(r"\[SRV\] ответ через (\d+) мс после фразы(?: \(из них решение платы (\d+) мс\))?")
STT_EARLY = re.compile(r"распознавание \d+ \+ (\d+) заранее")
EARLY = re.compile(r"(\d+) КБ ушли (?:заранее|во время фр)")
REQ = re.compile(r"отправка (\d+) КБ.*?сеть ~(\d+) мс, сервер (\d+) мс \(распознавание (\d+).*?LLM (\d+)")


def lines(secs):
    end = time.time() + secs
    while time.time() < end:
        line = p.readline().decode(errors="replace").rstrip()
        if line:
            log.write(f"{time.time():.1f} {line}\n")
            log.flush()
            yield line


rows = []
print("Готовлю колонку…", flush=True)
p.write(b"radio stop\n")
for _ in lines(2):
    pass
for i, phrase in enumerate(PHRASES[:args.n], 1):
    print(f"\n{i}/{args.n}. Скажите: «Привет, Сфера», дождитесь сигнала, потом: «{phrase}»", flush=True)
    total = req = None
    decide = 0
    end = time.time() + 30
    while time.time() < end and not req:
        for line in lines(0.5):
            if m := TOTAL.search(line):
                total, decide = int(m.group(1)), int(m.group(2) or 0)
            if total and (m := REQ.search(line)):
                req = tuple(int(x) for x in m.groups())
                break
    if not req:
        print("   (ответа с сервера не было — команда на плате или фраза не записалась)", flush=True)
        continue
    kb, net, server, asr, llm = req
    early = EARLY.search(line)
    stt_early = STT_EARLY.search(line)
    rows.append((total, net, asr, llm, kb, total - decide, decide))
    print(f"   до ответа {total} мс: отправка {kb} КБ" + (f" (из них заранее {early.group(1)} КБ)" if early else
                                                       " (целиком после фразы)") +
          f", решение платы {decide}, сеть {net} мс, распознавание {asr}"
          + (f" (+{stt_early.group(1)} пока плата решала)" if stt_early else "") + f", LLM {llm}", flush=True)
    end = time.time() + 30
    while time.time() < end:  # дождаться конца разговора (5 с без фразы)
        if any("жду wake word" in l for l in lines(0.5)):
            break

# Короткие команды выполняет сама плата: начатую отправку она обрывает.
# Проверить, что после этого всё работает как надо.
local = []
for cmd in ("громче", "тише"):
    print(f"\nКоманда колонке. Скажите: «Привет, Сфера», дождитесь сигнала, потом: «{cmd}»", flush=True)
    seen = []
    end = time.time() + 20
    while time.time() < end:
        got = list(lines(0.5))
        seen += got
        if any("жду wake word" in l for l in got):
            break
    done = any("→ выполняю" in l or "громкость" in l.lower() for l in seen)
    sent = any(TOTAL.search(l) for l in seen)
    errors = [l for l in seen if "оборвалась" in l or "не вышло" in l or "ошибка" in l.lower()]
    local.append((cmd, done, sent, errors))
    print(f"   {'выполнено на плате' if done and not sent else 'ушло на сервер' if sent else 'не узнано'}"
          + (f"; {errors[0]}" if errors else ""), flush=True)

print(f"\n=== {args.label or 'Итог'}: ответов {len(rows)} ===")
if rows:
    def stat(k):
        v = sorted(r[k] for r in rows)
        return f"медиана {v[len(v) // 2]}, макс {v[-1]}"
    print(f"до ответа, мс:     {stat(0)}")
    print(f"решение платы, мс: {stat(6)}")
    print(f"после решения, мс: {stat(5)}  ← так считали до v0.0.16")
    print(f"сеть, мс:          {stat(1)}; заминок > 1 с: {sum(r[1] > 1000 for r in rows)}")
    print(f"распознавание, мс: {stat(2)}  (сколько его ждали)")
    print(f"LLM, мс:           {stat(3)}")
print(f"Лог: {log.name}")
log.close()
