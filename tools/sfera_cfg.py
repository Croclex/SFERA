"""Общие функции инструментов датасета: чтение commands.yaml и WAV."""

import os
import wave

import numpy as np
import yaml

RATE = 16000
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_commands(path: str = os.path.join(ROOT, "commands.yaml")) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    for label, c in cfg["classes"].items():
        if not label.isascii() or not label.replace("_", "").isalnum():
            raise SystemExit(f"commands.yaml: метка '{label}' должна быть латиницей")
        c.setdefault("phrases", [])
        c.setdefault("weight", 1)
    return cfg


def synth_classes(cfg: dict, only: list[str] | None = None) -> dict:
    """Классы, для которых нужен синтез (всё, кроме noise)."""
    out = {k: v for k, v in cfg["classes"].items() if v["type"] != "noise" and v["phrases"]}
    if only:
        missing = set(only) - set(out)
        if missing:
            raise SystemExit(f"нет таких классов с фразами: {', '.join(sorted(missing))}")
        out = {k: v for k, v in out.items() if k in only}
    return out


def read_wav(path: str) -> np.ndarray:
    """Моно 16 бит → float32 в шкале int16 (−32768…32767)."""
    with wave.open(path) as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError(f"{path}: нужен моно 16 бит")
        if w.getframerate() != RATE:
            raise ValueError(f"{path}: нужна частота {RATE} Гц")
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)


def write_wav(path: str, x: np.ndarray) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pcm = np.clip(np.round(x), -32768, 32767).astype(np.int16)
    tmp = path + ".tmp"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    os.replace(tmp, path)


def frame_rms(x: np.ndarray, frame: int = RATE // 50) -> np.ndarray:
    """RMS по кадрам 20 мс."""
    n = len(x) // frame
    if n == 0:
        return np.zeros(1, dtype=np.float32)
    f = x[: n * frame].reshape(n, frame)
    return np.sqrt(np.mean(f * f, axis=1) + 1e-9)


def speech_bounds(x: np.ndarray, rel_db: float = -30.0, frame: int = RATE // 50) -> tuple[int, int] | None:
    """Границы речи: кадры громче (максимум + rel_db) дБ. None, если сигнала нет."""
    r = frame_rms(x, frame)
    peak = r.max()
    if peak < 1e-3:
        return None
    active = np.where(r >= peak * 10 ** (rel_db / 20))[0]
    return int(active[0] * frame), int(min(len(x), (active[-1] + 1) * frame))


def active_rms(x: np.ndarray) -> float:
    """Громкость речи: среднее RMS по 30 % самых громких кадров."""
    r = np.sort(frame_rms(x))
    return float(np.mean(r[-max(1, len(r) * 3 // 10):]))
