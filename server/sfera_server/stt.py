"""Распознавание речи: faster-whisper на CPU (int8)."""

import os
import threading

import numpy as np

# Подсказка модели: слова, которые колонка слышит чаще всего, и города, которые
# Whisper без подсказки коверкает («Батуми» → «Патуме»). Свои добавляются
# через SFERA_STT_PROMPT.
PROMPT = ("Разбуди меня. Поставь будильник. Поставь таймер. Напомни. Какая погода в Тбилиси, Батуми, "
          "Кутаиси, Москве? Какой курс биткоина, эфира, доллара, лари? Нужен зонт? Что надеть на улицу?")


class Stt:
    def __init__(self, models_dir: str, model: str, compute: str, threads: int, beam: int,
                 prompt_extra: str = "") -> None:
        from faster_whisper import WhisperModel
        self.name = model
        self.beam = beam
        self.prompt = (PROMPT + " " + prompt_extra).strip()
        self.model = WhisperModel(model, device="cpu", compute_type=compute, cpu_threads=threads,
                                  download_root=os.path.join(models_dir, "whisper"))
        self._lock = threading.Lock()

    def transcribe(self, pcm: bytes, prompt: str = "") -> str:
        """PCM 16 кГц 16 бит моно → текст. prompt — чего ждём вместо обычных
        команд (ответ на вопрос колонки)."""
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        with self._lock:  # модель одна: запросы по очереди
            segments, _ = self.model.transcribe(
                audio, language="ru", beam_size=self.beam, vad_filter=True,
                initial_prompt=prompt or self.prompt, condition_on_previous_text=False)
            return " ".join(s.text.strip() for s in segments).strip()
