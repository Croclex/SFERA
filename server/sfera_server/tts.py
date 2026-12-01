"""Синтез ответов голосом Silero (тот же голос, что во flash колонки)."""

import hashlib
import math
import os
import re
import threading

import httpx

import numpy as np
from scipy.signal import resample_poly

from .numbers import digits_to_words

# v5_6_ru: омографы, интонация вопроса, восклицания (v4_ru их не умела)
SILERO_URL = "https://models.silero.ai/models/tts/ru/v5_6_ru.pt"
RATE = 16000
LEVEL = 5000  # громкость речи как у фрагментов tools/build_voice.py


class Tts:
    def __init__(self, models_dir: str, speaker: str) -> None:
        import torch
        self.speaker = speaker
        path = os.path.join(models_dir, "silero_" + os.path.basename(SILERO_URL))
        if not os.path.exists(path):
            os.makedirs(models_dir, exist_ok=True)
            print(f"[TTS] скачиваю {SILERO_URL}", flush=True)
            # httpx берёт сертификаты из certifi: работает и там, где Python
            # не видит системные (Python из PlatformIO на macOS)
            with httpx.stream("GET", SILERO_URL, follow_redirects=True, timeout=120) as r, \
                    open(path + ".part", "wb") as f:
                r.raise_for_status()
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
            os.replace(path + ".part", path)
        torch.set_num_threads(max(1, (os.cpu_count() or 2) // 2))
        self.model = torch.package.PackageImporter(path).load_pickle("tts_models", "model")
        self.model.to(torch.device("cpu"))
        self._lock = threading.Lock()
        self._cache: dict[str, bytes] = {}

    @staticmethod
    def prepare(text: str) -> str:
        """Silero читает только кириллицу: цифры → слова, латиница и прочее убирается."""
        t = digits_to_words(text)
        t = t.replace("%", " процентов").replace("°", " градусов")
        t = re.sub(r"[^А-Яа-яЁё0-9 ,.!?:;\-—+()]", " ", t)
        return re.sub(r"\s+", " ", t).strip()

    def synth(self, text: str, speaker: str | None = None) -> bytes:
        """PCM 16 кГц 16 бит моно. Одинаковые фразы берутся из кэша.
        speaker — другой голос для этой фразы (прослушивание на /settings)."""
        speaker = speaker or self.speaker
        text = self.prepare(text)
        if not text:
            return b""
        key = hashlib.sha1(f"{speaker}|{text}".encode()).hexdigest()
        with self._lock:
            if key in self._cache:
                return self._cache[key]
            parts = []
            # Silero плохо переносит длинные тексты: синтез по предложениям
            for sent in re.split(r"(?<=[.!?])\s+", text):
                if not sent.strip():
                    continue
                audio = self.model.apply_tts(text=sent, speaker=speaker, sample_rate=48000,
                                             put_accent=True, put_yo=True).numpy()
                parts.append(audio)
                parts.append(np.zeros(48000 // 6, dtype=np.float32))  # пауза между предложениями
            x = np.concatenate(parts) * 32767
            g = math.gcd(48000, RATE)
            x = resample_poly(x, RATE // g, 48000 // g)
            r = np.sort(np.sqrt(np.mean(x[: len(x) // 320 * 320].reshape(-1, 320) ** 2, axis=1)))
            active = float(np.mean(r[-max(1, len(r) * 3 // 10):])) or 1.0
            x *= LEVEL / active
            peak = np.abs(x).max()
            if peak > 30000:
                x *= 30000 / peak
            pcm = np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes()
            if len(self._cache) > 500:
                self._cache.clear()
            self._cache[key] = pcm
            return pcm
