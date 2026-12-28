#pragma once
// Во время звонка модель принимает его писк за команды («Стоп» 1,00), поэтому
// окнам с писком верить нельзя. Но «Стоп» говорят как раз сразу после сигнала, и
// слово с писком попадает в одно окно. Отличаем по громкости: был ли после
// писка громкий звук — его издал уже человек. Чистый C++: проверяется на Mac
// (tools/ring_speech_test.cpp) на звуке с платы.

#include <math.h>
#include <stddef.h>
#include <stdint.h>

#include <algorithm>

#include "config.h"

// pcm — окно модели, from — отсчёт в нём, с которого писка уже нет
inline bool speechAfterRing(const int16_t *pcm, size_t n, size_t from) {
  constexpr size_t kFrame = AUDIO_SAMPLE_RATE / 50;  // 20 мс
  constexpr size_t kMax = 200;
  float rms[kMax], sorted[kMax];
  const size_t frames = std::min(n / kFrame, kMax);
  if (!frames) return false;
  for (size_t i = 0; i < frames; i++) {
    float sum = 0;
    for (size_t k = 0; k < kFrame; k++) sum += (float)pcm[i * kFrame + k] * pcm[i * kFrame + k];
    rms[i] = sorted[i] = sqrtf(sum / kFrame);
  }
  // Фон — по тихим кадрам всего окна: после писка может быть только само слово
  std::nth_element(sorted, sorted + frames / 5, sorted + frames);
  const float noise = std::min<float>(sorted[frames / 5], VAD_NOISE_MAX);
  const float thr = std::max<float>(noise * VAD_FACTOR, VAD_MIN_RMS);
  size_t loud = 0;
  for (size_t i = (from + kFrame - 1) / kFrame; i < frames; i++) loud += rms[i] > thr;
  return loud * 20 >= UTT_MIN_SPEECH_MS;
}
