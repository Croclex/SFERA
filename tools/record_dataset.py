#!/usr/bin/env python3
"""Запись датасета для Edge Impulse с микрофона колонки (INMP441).

Прошивка SFERA должна быть залита и подключена по USB. Скрипт отправляет
`rec <мс>` и сохраняет ответ в WAV: dataset/<label>/<label>.<время>.wav.
Имя файла начинается с метки, поэтому Edge Impulse сам проставит класс
при загрузке.

Примеры:
  # 60 произнесений wake word, Enter перед каждым
  python tools/record_dataset.py -p /dev/cu.wchusbserial110 -l privet_sfera -n 60

  # команда «мигни светодиодом»
  python tools/record_dataset.py -p /dev/cu.usbmodem1101 -l migni -n 60

  # фоновый шум без остановок: 40 клипов подряд
  python tools/record_dataset.py -p /dev/cu.wchusbserial110 -l noise -n 40 --auto

Нужен pyserial. Он уже есть в Python от PlatformIO:
  ~/.platformio/penv/bin/python tools/record_dataset.py ...
"""

import argparse
import array
import datetime
import os
import sys
import time
import wave

try:
    import serial
except ImportError:
    sys.exit("Нужен pyserial: запустите через ~/.platformio/penv/bin/python или pip install pyserial")


def open_port(port: str, baud: int) -> "serial.Serial":
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = baud
    ser.timeout = 0.2
    # DTR/RTS не трогаем: при dtr=False/rts=False pyserial сначала снимает DTR
    # при поднятом RTS, и USB Serial/JTAG ESP32-S3 перезагружает чип (а с ним
    # пропадают сохранённые в PSRAM срабатывания). По умолчанию сброса нет.
    ser.open()
    # При открытии порта нативного USB плата может перезагрузиться:
    # ждём, пока стартовый лог закончится (0,8 с тишины, максимум 6 с).
    start = last = time.time()
    while time.time() - start < 6 and time.time() - last < 0.8:
        if ser.read(4096):
            last = time.time()
    ser.reset_input_buffer()
    return ser


def read_line(ser: "serial.Serial", deadline: float) -> bytes:
    buf = b""
    while time.time() < deadline:
        c = ser.read(1)
        if not c:
            continue
        if c == b"\n":
            return buf.rstrip(b"\r")
        buf += c
    raise TimeoutError("нет ответа от платы")


def record(ser: "serial.Serial", ms: int) -> tuple[int, bytes]:
    ser.reset_input_buffer()
    ser.write(f"rec {ms}\n".encode())
    deadline = time.time() + ms / 1000 + 5

    while True:
        line = read_line(ser, deadline)
        if line.startswith(b"#ERR"):
            raise RuntimeError(line.decode(errors="replace"))
        if line.startswith(b"#WAV "):
            _, rate, nbytes = line.split()
            rate, nbytes = int(rate), int(nbytes)
            break

    data = b""
    while len(data) < nbytes:
        if time.time() > deadline:
            raise TimeoutError("данные пришли не полностью")
        data += ser.read(nbytes - len(data))

    # хвост "\n#END"
    end_deadline = time.time() + 1
    while time.time() < end_deadline:
        if read_line(ser, end_deadline) == b"#END":
            break
    return rate, data


def peak_of(pcm: bytes) -> int:
    samples = array.array("h", pcm)
    return max((abs(s) for s in samples), default=0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", required=True, help="порт платы (pio device list)")
    ap.add_argument("-l", "--label", required=True, help="метка класса: privet_sfera, migni, noise, unknown…")
    ap.add_argument("-n", "--count", type=int, default=30, help="сколько клипов записать")
    ap.add_argument("--ms", type=int, default=2000, help="длина клипа, мс (= окну модели!)")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--out", default="dataset", help="папка датасета")
    ap.add_argument("--auto", action="store_true", help="без Enter между клипами (для шума)")
    ap.add_argument("--pause", type=float, default=0.3, help="пауза между клипами в --auto, с")
    args = ap.parse_args()

    out_dir = os.path.join(args.out, args.label)
    os.makedirs(out_dir, exist_ok=True)
    ser = open_port(args.port, args.baud)

    print(f"Метка '{args.label}', {args.count} клипов по {args.ms} мс → {out_dir}/")
    if not args.auto:
        print("Нажимайте Enter и сразу говорите фразу. Ctrl+C — выход.\n")

    saved = 0
    try:
        while saved < args.count:
            if args.auto:
                time.sleep(args.pause)
            else:
                input(f"[{saved + 1}/{args.count}] Enter → говорите… ")

            rate, pcm = record(ser, args.ms)
            peak = peak_of(pcm)
            note = ""
            if peak < 1000 and args.label not in ("noise", "_noise"):
                note = "  ⚠ очень тихо (проверьте микрофон или увеличьте усиление)"
            elif peak >= 32000:
                note = "  ⚠ перегруз (говорите тише или уменьшите усиление MIC_SHIFT)"

            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            path = os.path.join(out_dir, f"{args.label}.{stamp}.wav")
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(pcm)
            saved += 1
            print(f"  сохранено {os.path.basename(path)}  пик {peak}{note}")
    except KeyboardInterrupt:
        print()
    finally:
        ser.close()

    print(f"Готово: {saved} файлов в {out_dir}/")


if __name__ == "__main__":
    main()
