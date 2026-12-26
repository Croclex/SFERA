"""Замер моделей распознавания на этом компьютере: точность и скорость.

Фразы синтезирует Silero (голоса, отличные от голоса ответов), к ним
добавляются реверберация и шум, затем каждая модель Whisper распознаёт их,
а правила разбирают текст. Живой голос распознаётся обычно не хуже.

  docker compose exec sfera python -m sfera_server.bench
  docker compose exec sfera python -m sfera_server.bench small medium large-v3-turbo
"""

import random
import sys
import time
from datetime import datetime

import numpy as np
from scipy.signal import fftconvolve, resample_poly

from .config import CONFIG
from .rules import parse

NOW = datetime(2026, 11, 30, 14, 25)
CASES = [
    ("Поставь будильник на семь тридцать утра", "alarm_set", {"hour": 7, "minute": 30}),
    ("Поставь будильник на девятнадцать ноль ноль", "alarm_set", {"hour": 19, "minute": 0}),
    ("Поставь будильник на восемь вечера", "alarm_set", {"hour": 20, "minute": 0}),
    ("Разбуди меня через двадцать минут", "alarm_set", {"hour": 14, "minute": 45}),
    ("Поставь будильник на шесть сорок пять", "alarm_set", {"hour": 6, "minute": 45}),
    ("Поставь таймер на пять минут", "timer_set", {"seconds": 300}),
    ("Поставь таймер на полтора часа", "timer_set", {"seconds": 5400}),
    ("Поставь таймер на один час двадцать минут", "timer_set", {"seconds": 4800}),
    ("Какая сегодня погода в Москве?", "weather", {"when": "today"}),
    ("Какая завтра погода в Батуми?", "weather", {"when": "tomorrow"}),
    ("Какая завтра погода в Санкт-Петербурге?", "weather", {"when": "tomorrow"}),
    ("Напомни мне позвонить маме в семь вечера", "reminder_set", {"hour": 19, "minute": 0}),
    ("Поставь музыку", "music_resume", {}),
    ("Который час?", "time", {}),
    ("Отмени будильник", "alarm_cancel", {}),
]
SPEAKERS = ["aidar", "baya", "eugene", "kseniya"]


def _room(x: np.ndarray, rnd: random.Random) -> np.ndarray:
    """Реверберация, шум комнаты 15–30 дБ ниже речи, тишина по краям."""
    rt60 = rnd.uniform(0.2, 0.6)
    n = int(rt60 * 16000)
    g = np.random.default_rng(rnd.getrandbits(32))
    h = g.standard_normal(n) * np.exp(-6.9 * np.arange(n) / 16000 / rt60) * 0.3
    h[0] = 1.0
    y = fftconvolve(x, h)[: len(x) + n // 2]
    y = np.concatenate([np.zeros(8000), y, np.zeros(8000)])
    rms = np.sqrt(np.mean(y ** 2))
    noise = np.cumsum(g.standard_normal(len(y)))  # «коричневый» шум, как гул комнаты
    noise -= np.convolve(noise, np.ones(400) / 400, "same")
    noise *= rms / (np.sqrt(np.mean(noise ** 2)) + 1e-9) / 10 ** (rnd.uniform(15, 30) / 20)
    y = y + noise
    return (y / (np.abs(y).max() + 1e-9) * 12000).astype("<i2").tobytes()


def make_clips() -> list[tuple[bytes, str, str, dict]]:
    from .tts import Tts
    tts = Tts(CONFIG.models_dir, "aidar")
    rnd = random.Random(1)
    clips = []
    for text, intent, slots in CASES:
        for sp in SPEAKERS:
            # Silero умеет 8/24/48 кГц, не 16: синтез в 48 и передискретизация
            audio = tts.model.apply_tts(text=text, speaker=sp, sample_rate=48000, put_accent=True, put_yo=True)
            x = resample_poly(audio.numpy(), 1, 3) * 20000
            clips.append((_room(x, rnd), text, intent, slots))
    return clips


def main() -> None:
    models = sys.argv[1:] or [CONFIG.stt_model]
    print(f"Синтезирую {len(CASES) * len(SPEAKERS)} тестовых фраз…", flush=True)
    clips = make_clips()
    from .stt import Stt
    for name in models:
        print(f"\nМодель {name}: загрузка (первый раз — скачивание)…", flush=True)
        stt = Stt(CONFIG.models_dir, name, CONFIG.stt_compute, CONFIG.stt_threads, CONFIG.stt_beam,
                  CONFIG.stt_prompt)
        stt.transcribe(clips[0][0])  # прогрев
        ok, times, bad = 0, [], []
        for pcm, text, intent, slots in clips:
            t0 = time.time()
            heard = stt.transcribe(pcm)
            times.append((time.time() - t0) * 1000)
            r = parse(heard, NOW)
            if r and r.intent == intent and all(r.slots.get(k) == v for k, v in slots.items()):
                ok += 1
            else:
                bad.append(f"«{text}» → «{heard}»")
        times.sort()
        print(f"Модель {name}: верно {ok}/{len(clips)}, время на фразу: медиана {times[len(times) // 2]:.0f} мс, "
              f"худшее {times[-1]:.0f} мс")
        for b in bad:
            print("   ✗", b)
    print("\nВыберите самую точную модель, у которой медиана укладывается в 1,5–2 с, и запишите её в "
          ".env (SFERA_STT_MODEL), затем: docker compose up -d")


if __name__ == "__main__":
    main()
