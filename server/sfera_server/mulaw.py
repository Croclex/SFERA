"""G.711 µ-law: 16-битный PCM ↔ 8 бит на отсчёт.

Колонка через интернет шлёт фразу и получает голос ответа в µ-law: вдвое
меньше байт, а скорость TCP у ESP32 через Funnel — около 33 КБ/с. Кодировка
та же, что в прошивке (src/mulaw.h); раскодировка совпадает с audioop.ulaw2lin.
"""

import numpy as np

_BIAS = 0x84
_CLIP = 32635


def _decode_table() -> np.ndarray:
    u = ~np.arange(256, dtype=np.int32) & 0xFF
    exp = (u >> 4) & 0x07
    mant = u & 0x0F
    mag = (((mant << 3) + _BIAS) << exp) - _BIAS
    return np.where(u & 0x80, -mag, mag).astype(np.int16)


_DECODE = _decode_table()


def decode(data: bytes) -> bytes:
    """µ-law → PCM 16 бит (little-endian)."""
    return _DECODE[np.frombuffer(data, dtype=np.uint8)].astype("<i2").tobytes()


def encode(pcm: bytes) -> bytes:
    """PCM 16 бит (little-endian) → µ-law."""
    x = np.frombuffer(pcm, dtype="<i2").astype(np.int32)
    sign = np.where(x < 0, 0x80, 0)
    mag = np.minimum(np.abs(x), _CLIP) + _BIAS
    exp = np.floor(np.log2(mag)).astype(np.int32) - 7  # mag ≥ 0x84 → exp ≥ 0
    mant = (mag >> (exp + 3)) & 0x0F
    return (~(sign | (exp << 4) | mant) & 0xFF).astype(np.uint8).tobytes()
