#!/usr/bin/env python3
"""Замер Wi-Fi у платы: сигнал (дБм) и ровность связи (пинг с MiniPC).

Отправка фразы на сервер иногда встаёт на 1–3 с: при слабом сигнале теряются
пакеты, и TCP ждёт повтора. Скрипт перезагружает плату по кабелю, берёт из
лога её IP и сигнал, потом пингует её N раз с MiniPC (тот же путь, что у
фразы: плата → роутер → MiniPC; пинг с Mac добавил бы скачки Wi-Fi самого Mac) и сводит: средняя задержка,
скачки > 100 и > 300 мс, потери. Голос не нужен — удобно сравнивать места.

    python3 tools/wifi_check.py [--port …] [--n 300] [--label «у окна»]
"""
import argparse
import re
import subprocess
import time

import serial

ap = argparse.ArgumentParser()
ap.add_argument("--port", default="/dev/cu.usbmodem5A4E1133661")
ap.add_argument("--n", type=int, default=300, help="сколько пингов (по 0,2 с)")
ap.add_argument("--label", default="", help="подпись места для итога")
ap.add_argument("--minipc", default="alexey@192.168.100.9")
ap.add_argument("--key", default="~/.ssh/sfera_minipc")
args = ap.parse_args()

p = serial.Serial(args.port, 921600, timeout=0.2)
p.setDTR(False)
p.setRTS(True)
time.sleep(0.1)
p.setRTS(False)
ip = rssi = None
end = time.time() + 25
while time.time() < end and not ip:
    m = re.search(r"IP ([\d.]+), сигнал (-?\d+) дБм", p.readline().decode(errors="replace"))
    if m:
        ip, rssi = m.group(1), int(m.group(2))
p.close()
if not ip:
    raise SystemExit("Плата не подключилась к Wi-Fi за 25 с")
print(f"Плата {ip}, сигнал {rssi} дБм — пингую с MiniPC {args.n} раз (~{args.n // 5 + 20} с)…", flush=True)
time.sleep(20)  # дать плате дозагрузиться: после старта она проверяет обновления и сервер

import os  # noqa: E402
out = subprocess.run(["ssh", "-i", os.path.expanduser(args.key), "-o", "ConnectTimeout=5", args.minipc,
                      f"ping -c {args.n} -i 0.2 {ip}"], capture_output=True, text=True).stdout
times = [float(t) for t in re.findall(r"time=([\d.]+)", out)]
lost = args.n - len(times)
times.sort()
med = times[len(times) // 2] if times else 0
p95 = times[int(len(times) * 0.95)] if times else 0
print(f"\n=== {args.label or 'Итог'} ===")
print(f"сигнал {rssi} дБм; пинг: медиана {med:.0f} мс, 95 % — до {p95:.0f} мс, макс {max(times, default=0):.0f} мс")
print(f"скачки > 100 мс: {sum(t > 100 for t in times)}, > 300 мс: {sum(t > 300 for t in times)}; "
      f"потеряно {lost} из {args.n}")
