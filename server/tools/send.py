#!/usr/bin/env python3
"""Проверка сервера без платы: отправляет WAV (16 кГц моно) или текст и
печатает ответ. С --play проигрывает ответ голосом (macOS afplay / Linux aplay).

  python server/tools/send.py http://minipc.local:8765 --text "поставь будильник на семь"
  python server/tools/send.py http://localhost:8765 clip.wav --play
  python server/tools/send.py http://localhost:8765 --weather tomorrow

Ключ доступа (SFERA_KEY сервера) — --key или переменная окружения SFERA_KEY.

Только стандартная библиотека Python.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import wave


KEY = os.environ.get("SFERA_KEY", "")


def headers(extra: dict | None = None) -> dict:
    h = dict(extra or {})
    if KEY:
        h["X-Sfera-Key"] = KEY
    return h


def post(url: str, data: bytes, ctype: str) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers({"Content-Type": ctype}), method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


def play(base: str, path: str) -> None:
    with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers()), timeout=30) as r:
        pcm = r.read()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        with wave.open(f, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm)
    player = shutil.which("afplay") or shutil.which("aplay")
    if player:
        subprocess.run([player, f.name], check=False)
    else:
        print(f"ответ сохранён: {f.name}")
        return
    os.unlink(f.name)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("server", help="адрес сервера, например http://localhost:8765")
    ap.add_argument("wav", nargs="?", help="WAV 16 кГц 16 бит моно")
    ap.add_argument("--text", help="фраза текстом вместо звука")
    ap.add_argument("--weather", choices=["now", "today", "tomorrow"], help="как локальная команда погоды")
    ap.add_argument("--play", action="store_true", help="проиграть ответ")
    ap.add_argument("--key", help="ключ доступа (иначе из переменной SFERA_KEY)")
    args = ap.parse_args()
    global KEY
    KEY = args.key or KEY
    base = args.server.rstrip("/")

    if args.text:
        res = post(base + "/v1/text", json.dumps({"text": args.text}).encode(), "application/json")
    elif args.weather:
        res = post(base + "/v1/intent", json.dumps({"intent": "weather", "when": args.weather}).encode(),
                   "application/json")
    elif args.wav:
        with wave.open(args.wav) as w:
            if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
                sys.exit("нужен WAV 16 кГц, моно, 16 бит")
            pcm = w.readframes(w.getnframes())
        res = post(base + "/v1/utterance", pcm, "application/octet-stream")
    else:
        sys.exit("укажите WAV, --text или --weather")

    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.play and res.get("audio"):
        play(base, res["audio"])


if __name__ == "__main__":
    main()
