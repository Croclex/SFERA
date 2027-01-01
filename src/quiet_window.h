#pragma once
// В тихой комнате модель изредка слышит команды там, где никто не говорил
// (модель 1.0.21: 30 раз за 36 минут, чаще «Тише» и «Стоп»). Отличаем по
// громкости самого громкого места в окне. Низкий гул не считается: ниже 200 Гц
// у микрофона почти весь фон. Чистый C++: проверяется на Mac
// (tools/quiet_window_test.cpp) на звуке с платы.

#include <math.h>
#include <stddef.h>
#include <stdint.h>

#include <algorithm>

#include "config.h"

// Самые громкие 100 мс окна модели: RMS выше 200 Гц
inline float windowLoudness(const int16_t *pcm, size_t n) {
  constexpr size_t kHop = AUDIO_SAMPLE_RATE / 20;  // 50 мс, кадр — два шага
  // Фильтр верхних частот второго порядка (Баттерворт), 200 Гц
  const float w = 2.0f * (float)M_PI * 200.0f / AUDIO_SAMPLE_RATE;
  const float c = cosf(w), alpha = sinf(w) * (float)M_SQRT1_2, a0 = 1 + alpha;
  const float b0 = (1 + c) / 2 / a0, a1 = -2 * c / a0, a2 = (1 - alpha) / a0;
  float x1 = n ? pcm[0] : 0, x2 = x1, y1 = 0, y2 = 0;
  float prev = 0, best = 0;
  for (size_t i = 0; i + kHop <= n; i += kHop) {
    float sum = 0;
    for (size_t k = i; k < i + kHop; k++) {
      const float x = pcm[k];
      const float y = b0 * (x - 2 * x1 + x2) - a1 * y1 - a2 * y2;
      x2 = x1;
      x1 = x;
      y2 = y1;
      y1 = y;
      sum += y * y;
    }
    if (i) best = std::max(best, prev + sum);
    prev = sum;
  }
  return sqrtf(best / (2 * kHop));
}
