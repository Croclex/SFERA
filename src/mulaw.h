#pragma once
// G.711 µ-law: 16-битный PCM ↔ 8 бит на отсчёт. Через интернет колонка шлёт
// фразу и получает голос ответа в µ-law — вдвое меньше байт: скорость TCP у
// ESP32 (окно 5,7 КБ) через Funnel упирается в ~33 КБ/с. Та же кодировка —
// на сервере (server/sfera_server/mulaw.py).

#include <stddef.h>
#include <stdint.h>

namespace Mulaw {

inline uint8_t encode(int16_t s) {
  constexpr int kBias = 0x84, kClip = 32635;
  int x = s;
  const uint8_t sign = x < 0 ? 0x80 : 0;
  if (x < 0) x = -x;
  if (x > kClip) x = kClip;
  x += kBias;
  int exp = 7;
  for (int mask = 0x4000; exp > 0 && !(x & mask); mask >>= 1) exp--;
  const uint8_t mant = (x >> (exp + 3)) & 0x0F;
  return ~(sign | (exp << 4) | mant);
}

inline int16_t decode(uint8_t u) {
  u = ~u;
  const int exp = (u >> 4) & 0x07;
  const int mag = ((((u & 0x0F) << 3) + 0x84) << exp) - 0x84;
  return (u & 0x80) ? -mag : mag;
}

inline void encode(const int16_t *pcm, uint8_t *out, size_t n) {
  for (size_t i = 0; i < n; i++) out[i] = encode(pcm[i]);
}

// На месте: n байт µ-law с адреса buf + off (off ≥ n) → n отсчётов int16 с
// начала буфера. Запись (байты 2i, 2i+1) не обгоняет чтение (байт off+i).
inline void decodeInPlace(uint8_t *buf, size_t off, size_t n) {
  auto *out = reinterpret_cast<int16_t *>(buf);
  for (size_t i = 0; i < n; i++) {
    const uint8_t u = buf[off + i];
    out[i] = decode(u);
  }
}

}  // namespace Mulaw
