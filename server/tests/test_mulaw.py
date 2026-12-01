"""µ-law: раскодировка по стандарту G.711, кодировка обратима с точностью шага."""

import numpy as np

from sfera_server import mulaw


def test_decode_table_matches_g711():
    # Опорные точки G.711: 0xFF/0x7F — ноль, 0x80 — максимум, 0x00 — минимум
    pcm = np.frombuffer(mulaw.decode(bytes([0xFF, 0x7F, 0x80, 0x00])), "<i2")
    assert list(pcm) == [0, 0, 32124, -32124]


def test_roundtrip_error_within_step():
    x = np.arange(-32768, 32768, 7, dtype="<i2")
    y = np.frombuffer(mulaw.decode(mulaw.encode(x.tobytes())), "<i2").astype(int)
    err = np.abs(y - x.astype(int))
    # Шаг µ-law растёт с амплитудой: ошибка — не больше половины шага (+ отсечка у края)
    assert np.all(err <= np.maximum(np.abs(x.astype(int)) // 16, 8) + 644 * (np.abs(x.astype(int)) > 32124))


def test_encode_halves_size():
    assert len(mulaw.encode(b"\x00\x00" * 1000)) == 1000
