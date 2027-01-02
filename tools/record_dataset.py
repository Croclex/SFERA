#!/usr/bin/env python3
"""Запись датасета для Edge Impulse с микрофона колонки (INMP441).

Прошивка SFERA должна быть залита и подключена по USB. Скрипт отправляет
`rec <мс>` и сохраняет ответ в WAV: ml/datasets/dataset/<label>/<label>.<время>.wav.
Имя файла начинается с метки, поэтому Edge Impulse сам проставит класс
при загрузке.

Примеры:
  # 60 произнесений wake word, Enter перед каждым
  python tools/record_dataset.py -p /dev/cu.wchusbserial110 -l privet_sfera -n 60

  # команда «мигни светодиодом»
  python tools/record_dataset.py -p /dev/cu.usbmodem1101 -l migni -n 60

  # фоновый шум без остановок: 40 клипов подряд
  python tools/record_dataset.py -p /dev/cu.wchusbserial110 -l noise -n 40 --auto

  # живой проверочный набор: все классы из commands.yaml по очереди, скрипт
  # подсказывает фразу перед каждым клипом → ml/datasets/dataset_live/
  .venv-tts/bin/python tools/record_dataset.py -p /dev/cu.usbmodem1101 --live

Нужен pyserial. Он уже есть в Python от PlatformIO:
  ~/.platformio/penv/bin/python tools/record_dataset.py ...
"""

import argparse
import array
import datetime
import os
import random
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from paths import data  # noqa: E402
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


def set_kws(ser: "serial.Serial", on: bool) -> None:
    """Распознавание на плате вкл/выкл: пока пишется датасет, записанное
    «Привет, Сфера» не должно будить колонку (её ответ попал бы в клипы).
    Старая прошивка команду не знает и просто её игнорирует."""
    ser.write(b"kws on\n" if on else b"kws off\n")
    time.sleep(0.3)
    ser.reset_input_buffer()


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


def check_level(label: str, peak: int) -> str:
    if peak < 1000 and label not in ("noise", "_noise"):
        return "  ⚠ очень тихо (проверьте микрофон или увеличьте усиление)"
    if peak >= 32000:
        return "  ⚠ перегруз (говорите тише или уменьшите усиление MIC_SHIFT)"
    return ""


def save_clip(out_dir: str, label: str, rate: int, pcm: bytes) -> str:
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = os.path.join(out_dir, f"{label}.{stamp}.wav")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return path


# --- Живой проверочный набор ---------------------------------------------------

LIVE_LOG = "phrases.tsv"  # файл → метка → фраза: что именно было сказано


def display_phrases(phrases: list[str]) -> list[str]:
    """Фразы для подсказки: без ударений «+» и конечной пунктуации, без
    повторов («Стоп!» и «Стоп.» звучат одинаково)."""
    out = []
    for p in phrases:
        t = p.replace("+", "").strip().rstrip(".!?").strip()
        if t and t not in out:
            out.append(t)
    return out


def live_plan(cfg: dict, count: int, only: list[str] | None) -> list[tuple[str, str, int, list[str]]]:
    """(метка, тип, сколько клипов, фразы) в порядке записи: wake word,
    команды, unknown, в конце тишина."""
    order = {"wake": 0, "local": 1, "negative": 2, "noise": 3}
    items = []
    for label, c in cfg["classes"].items():
        if only and label not in only:
            continue
        n = count * int(c.get("weight", 1))
        items.append((order.get(c["type"], 1), label, c["type"], n, display_phrases(c["phrases"])))
    if only:
        missing = set(only) - {i[1] for i in items}
        if missing:
            raise SystemExit(f"нет таких классов в commands.yaml: {', '.join(sorted(missing))}")
    items.sort(key=lambda i: i[0])
    return [(label, kind, n, ph) for _, label, kind, n, ph in items]


def existing(out_dir: str, label: str) -> list[str]:
    d = os.path.join(out_dir, label)
    if not os.path.isdir(d):
        return []
    return sorted(f for f in os.listdir(d) if f.startswith(label + ".") and f.endswith(".wav"))


def logged(out_dir: str, label: str, phrase: str) -> list[str]:
    """Клипы этой метки, записанные с этой подсказкой (по phrases.tsv)."""
    log = os.path.join(out_dir, LIVE_LOG)
    if not os.path.exists(log):
        return []
    with open(log, encoding="utf-8") as f:
        rows = [l.rstrip("\n").split("\t") for l in f]
    return [x[0] for x in rows if x[1:] == [label, phrase] and os.path.exists(os.path.join(out_dir, label, x[0]))]


def signal(ok: bool) -> None:
    """Короткий звук Mac: говорящий далеко и экрана не видит."""
    name = "Glass" if ok else "Basso"
    try:
        subprocess.run(["afplay", f"/System/Library/Sounds/{name}.aiff"], check=False)
    except OSError:
        print("\a", end="", flush=True)  # не macOS


def phrase_for(label: str, phrases: list[str], i: int, focus: set[str] | None = None, seed: str = "") -> str:
    """i-й клип класса. Фразы идут по кругу; у unknown — в перемешанном, но
    постоянном порядке (после перезапуска продолжается та же очередь).
    Фразы из focus встречаются втрое чаще (слабые места модели)."""
    if not phrases:
        return ""
    if focus:
        phrases = [p for p in phrases for _ in range(3 if p.lower() in focus else 1)]
    if len(phrases) > 8 and not focus:
        rnd = random.Random(label + seed)  # своя очередь в каждой папке
        phrases = phrases[:]
        rnd.shuffle(phrases)
    return phrases[i % len(phrases)]


def log_phrase(out_dir: str, path: str, label: str, phrase: str) -> None:
    with open(os.path.join(out_dir, LIVE_LOG), "a", encoding="utf-8") as f:
        f.write(f"{os.path.basename(path)}\t{label}\t{phrase}\n")


def unlog(out_dir: str, name: str) -> None:
    log = os.path.join(out_dir, LIVE_LOG)
    if not os.path.exists(log):
        return
    with open(log, encoding="utf-8") as f:
        lines = [l for l in f if not l.startswith(name + "\t")]
    with open(log, "w", encoding="utf-8") as f:
        f.writelines(lines)


def countdown(prompt: str, seconds: int) -> str:
    """Вместо Enter, когда говорят издалека: отсчёт, потом зелёная полоса на
    несколько строк — её видно через комнату."""
    print(prompt)
    for s in range(seconds, 0, -1):
        print(f"\r  {s}… ", end="", flush=True)
        time.sleep(1)
    width = shutil.get_terminal_size().columns
    print("\r\033[42;30m" + "\n".join(["ГОВОРИТЕ ".center(width)] * 5) + "\033[0m", flush=True)
    return ""


def run_live(ser: "serial.Serial", args) -> bool:
    """True — записано всё, что просили."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from sfera_cfg import load_commands

    only = [x.strip() for x in args.label.split(",")] if args.label else None
    focus = {x.strip().lower() for x in args.focus.split(",")} if args.focus else None
    # --phrases: только эти фразы (через «;» — в самих фразах бывают запятые).
    # Класс, ни одна фраза которого не названа, пишется целиком.
    only_ph = {x.strip().lower() for x in args.phrases.split(";") if x.strip()} if args.phrases else None
    plan = live_plan(load_commands(), args.count, only)
    if only_ph:
        plan = [(l, k, n, [p for p in ph if p.lower() in only_ph] or ph) for l, k, n, ph in plan]
    if args.say:
        if len(plan) != 1:
            raise SystemExit("--say: нужна ровно одна метка в -l")
        say = [x.strip() for x in args.say.split(";") if x.strip()]
        if args.note:
            say = [f"{x} ({args.note})" for x in say]
        plan = [(plan[0][0], plan[0][1], args.say_count or len(say), say)]
    out = args.out

    def done_clips(label: str, phrases: list[str]) -> list[str]:
        # С --note считаются только клипы этого типа: следующий тип той же
        # фразы пишется в ту же папку с нуля
        return logged(out, label, phrases[0]) if args.note else existing(out, label)

    total = sum(n for _, _, n, _ in plan)
    done_before = sum(min(n, len(done_clips(l, ph))) for l, _, n, ph in plan)
    print(f"Живой набор → {out}/: {len(plan)} классов, {total} клипов"
          + (f", уже записано {done_before}" if done_before else ""))
    print("Перед каждым клипом — фраза, которую нужно сказать.\n"
          "  Enter — записать (говорите сразу, на запись 2 с)\n"
          "  r — переписать предыдущий клип   s — пропустить класс   q — выйти\n"
          "Говорите как обычно: с разного расстояния, громче и тише.\n"
          "Прервать можно в любой момент — следующий запуск продолжит с того же места.\n")

    for label, kind, n, phrases in plan:
        have = done_clips(label, phrases)
        if len(have) >= n:
            continue
        out_dir = os.path.join(out, label)
        print(f"=== {label}: {len(have)}/{n} ===")

        if kind == "noise":
            ans = input("Тишина: молчите, клипы пишутся подряд. Enter — начать, s — пропустить, q — выйти: ").strip().lower()
            if ans == "q":
                return False
            if ans == "s":
                continue
            for i in range(len(have), n):
                time.sleep(args.pause)
                rate, pcm = record(ser, args.ms)
                path = save_clip(out_dir, label, rate, pcm)
                log_phrase(out, path, label, "")
                print(f"  [{i + 1}/{n}] пик {peak_of(pcm)}")
            continue

        if kind == "negative":
            print("Похожие на команды фразы и обычная речь: колонка НЕ должна на них реагировать.")
        last = None
        i = len(have)
        while i < n:
            phrase = phrase_for(label, phrases, i, focus if kind != "negative" else None,
                                "" if os.path.basename(os.path.normpath(out)) == "dataset_live"
                                else os.path.basename(os.path.normpath(out)))
            ask = f"[{label} {i + 1}/{n}] скажите: «{phrase}»"
            ans = countdown(ask, args.countdown) if args.countdown else input(ask + "   Enter → ").strip().lower()
            if ans == "q":
                return False
            if ans == "s":
                break
            if ans == "r":
                if last and os.path.exists(last):
                    os.remove(last)
                    unlog(out, os.path.basename(last))
                    i -= 1
                    last = None
                    print("  предыдущий клип удалён, запишите его заново")
                else:
                    print("  переписать можно только последний клип этого класса")
                continue
            rate, pcm = record(ser, args.ms)
            peak = peak_of(pcm)
            last = save_clip(out_dir, label, rate, pcm)
            log_phrase(out, last, label, phrase)
            note = check_level(label, peak)
            print(f"  ✓ пик {peak}{note}" + ("  (r — переписать)" if note else ""))
            i += 1

    done = sum(min(n, len(done_clips(l, ph))) for l, _, n, ph in plan)
    print(f"\nГотово: {done} из {total} клипов в {out}/"
          + ("" if done >= total else ". Запустите снова, чтобы дописать остальное."))
    return done >= total


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", required=True, help="порт платы (pio device list)")
    ap.add_argument("-l", "--label", help="метка класса: privet_sfera, migni, noise, unknown… "
                    "(с --live — необязательно: только эти классы, через запятую)")
    ap.add_argument("-n", "--count", type=int, help="сколько клипов записать (с --live — на класс, по умолчанию 12)")
    ap.add_argument("--ms", type=int, default=2000, help="длина клипа, мс (= окну модели!)")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--out", help="папка датасета (по умолчанию ml/datasets/dataset, с --live — ml/datasets/dataset_live; имя без пути — внутри ml/datasets)")
    ap.add_argument("--auto", action="store_true", help="без Enter между клипами (для шума)")
    ap.add_argument("--pause", type=float, default=0.3, help="пауза между клипами в --auto, с")
    ap.add_argument("--live", action="store_true", help="живой проверочный набор: все классы по очереди с подсказкой фразы")
    ap.add_argument("--focus", help="с --live: эти фразы втрое чаще, через запятую («Отбой,Тише»)")
    ap.add_argument("--say", help="с --live и одной меткой -l: говорить эти фразы вместо фраз из commands.yaml, "
                    "через «;» (например, контрольные вопросы, которых нет в обучении); с -n — по кругу, всего n клипов")
    ap.add_argument("--phrases", help="с --live: только эти фразы, через «;» («Отбой;Привет, Сфера»)")
    ap.add_argument("--note", help="с --say и одной фразой: тип записи («тихо», «издалека») — пометка к фразе; "
                    "-n клипов считается отдельно для каждого типа")
    ap.add_argument("--signal", action="store_true", help="с --live: звук, когда всё записано (другой — если запись сорвалась)")
    ap.add_argument("--countdown", type=int, default=0, metavar="С",
                    help="с --live: не ждать Enter, а начинать запись после отсчёта в столько секунд (говорить издалека)")
    args = ap.parse_args()
    if args.note and (not args.say or ";" in args.say):
        ap.error("--note: нужна ровно одна фраза в --say")
    # Имя без пути (dataset_voice4) — папка внутри ml/datasets
    if args.out and os.sep not in args.out:
        args.out = data(args.out)

    args.say_count = args.count
    if args.live:
        args.count = args.count or 12
        args.out = args.out or data("dataset_live")
    else:
        if not args.label:
            ap.error("нужна метка -l (или --live для всего набора)")
        args.count = args.count or 30
        args.out = args.out or data("dataset")

    ser = open_port(args.port, args.baud)
    set_kws(ser, False)
    result = None  # None — прервано человеком, сигнал не нужен
    try:
        if args.live:
            result = run_live(ser, args) or None
        else:
            run_single(ser, args)
    except (KeyboardInterrupt, EOFError):
        print()
    except Exception:
        result = False
        raise
    finally:
        if args.signal and result is not None:
            signal(result)
        set_kws(ser, True)
        ser.close()


def run_single(ser: "serial.Serial", args) -> None:
    out_dir = os.path.join(args.out, args.label)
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
            path = save_clip(out_dir, args.label, rate, pcm)
            saved += 1
            print(f"  сохранено {os.path.basename(path)}  пик {peak}{check_level(args.label, peak)}")
    finally:
        print(f"Готово: {saved} файлов в {out_dir}/")


if __name__ == "__main__":
    main()
