#include "led.h"

#include "config.h"

namespace {
Led::Mode s_mode = Led::Mode::Idle;

bool s_blinking = false;
uint32_t s_blinkStart = 0;
uint8_t s_blinkTimes = 0;
uint8_t s_br = 0, s_bg = 0, s_bb = 0;
uint16_t s_onMs = 0, s_offMs = 0;

uint8_t s_lastR = 1, s_lastG = 1, s_lastB = 1;  // заведомо не 0, чтобы первый write прошёл

void setRgb(uint8_t r, uint8_t g, uint8_t b) {
  if (r == s_lastR && g == s_lastG && b == s_lastB) return;
  s_lastR = r;
  s_lastG = g;
  s_lastB = b;
  rgbLedWrite(RGB_LED_PIN, r, g, b);
}

uint8_t scale(uint8_t v) { return (uint16_t)v * LED_BRIGHTNESS / 255; }

// Пишется из loop(), читается задачей светодиода на другом ядре
volatile bool s_flashing = false;
volatile uint32_t s_flashEnd = 0;

// --- Анимация «слушаю»: мягкое перетекание цветов в духе Siri на HomePod ---
// Опорные цвета (линейная яркость 0..1): розовый, фиолетовый, синий, бирюзовый.
// Между ними — плавная интерполяция (smoothstep), сверху медленное «дыхание»
// и лёгкое покачивание фазы, затем гамма-коррекция: на малой яркости
// без неё шаги заметны глазу, а смешанные цвета выглядят грязно.
struct Rgbf {
  float r, g, b;
};
const Rgbf kPalette[] = {
    {1.00f, 0.15f, 0.55f},  // розовый
    {0.55f, 0.20f, 1.00f},  // фиолетовый
    {0.10f, 0.35f, 1.00f},  // синий
    {0.05f, 0.85f, 0.85f},  // бирюзовый
};
constexpr int kPaletteSize = sizeof(kPalette) / sizeof(kPalette[0]);

uint8_t gammaByte(float v, float maxOut) {
  if (v < 0) v = 0;
  if (v > 1) v = 1;
  return (uint8_t)(powf(v, 2.2f) * maxOut + 0.5f);
}

void listeningColor(uint32_t now, uint8_t &r, uint8_t &g, uint8_t &b) {
  constexpr float kTwoPi = 6.2831853f;
  // Фазы считаем по остатку от целых мс: float от большого millis() теряет точность
  auto phase = [now](uint32_t periodMs) { return (float)(now % periodMs) / periodMs; };
  // Позиция в палитре: равномерный ход + покачивание, чтобы движение было «живым»
  float pos = phase(LED_RAINBOW_PERIOD_MS) * kPaletteSize + 0.175f * sinf(kTwoPi * phase(4600));
  pos = fmodf(pos, (float)kPaletteSize);
  if (pos < 0) pos += kPaletteSize;
  const int i = (int)pos;
  float k = pos - i;
  k = k * k * (3 - 2 * k);  // smoothstep: без изломов на опорных цветах
  const Rgbf &a = kPalette[i];
  const Rgbf &c = kPalette[(i + 1) % kPaletteSize];
  // «Дыхание» яркости 85–100 %
  const float lvl = 0.925f + 0.075f * sinf(kTwoPi * phase(3400));
  const float maxOut = LED_LISTEN_BRIGHTNESS;
  r = gammaByte((a.r + (c.r - a.r) * k) * lvl, maxOut);
  g = gammaByte((a.g + (c.g - a.g) * k) * lvl, maxOut);
  b = gammaByte((a.b + (c.b - a.b) * k) * lvl, maxOut);
}
}  // namespace

// Светодиод обновляется в своей задаче, а не из loop(): вывод в Serial без
// открытого порта блокирует loop() на таймауты USB, и вспышка «залипала».
static void ledTask(void *) {
  for (;;) {
    Led::update(millis());
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

void Led::begin() {
  setRgb(0, 0, 0);
  // Ядро 1, вместе с loop(): на ядре 0 работает распознавание
  xTaskCreatePinnedToCore(ledTask, "led", 3072, nullptr, 3, nullptr, 1);
}

uint32_t s_lastUpdate = 0, s_maxGap = 0;

void Led::printState(Print &out) {
  out.printf("[LED] mode %d, flash %d, blink %d, rgb %u %u %u, max gap %lu ms\n", (int)s_mode, s_flashing,
             s_blinking, s_lastR, s_lastG, s_lastB, (unsigned long)s_maxGap);
  s_maxGap = 0;
}

void Led::setMode(Mode mode) { s_mode = mode; }

uint32_t Led::flash() {
  s_flashEnd = millis() + LED_FLASH_MS;  // задача светодиода покажет её в течение 10 мс
  s_flashing = true;
  return LED_FLASH_MS;
}

void Led::blink(uint8_t times, uint8_t r, uint8_t g, uint8_t b, uint16_t onMs, uint16_t offMs) {
  s_blinking = true;
  const uint32_t now = millis();
  s_blinkStart = s_flashing && (int32_t)(s_flashEnd - now) > 0 ? s_flashEnd : now;
  s_blinkTimes = times;
  s_br = r;
  s_bg = g;
  s_bb = b;
  s_onMs = onMs;
  s_offMs = offMs;
}

void Led::update(uint32_t now) {
  const uint32_t t = millis();
  if (s_lastUpdate && t - s_lastUpdate > s_maxGap) s_maxGap = t - s_lastUpdate;
  s_lastUpdate = t;
  if (s_flashing) {
    if ((int32_t)(s_flashEnd - now) > 0) {
      setRgb(255, 255, 255);
      return;
    }
    s_flashing = false;
  }

  if (s_blinking && (int32_t)(now - s_blinkStart) >= 0) {
    const uint32_t period = s_onMs + s_offMs;
    const uint32_t elapsed = now - s_blinkStart;
    if (elapsed < period * s_blinkTimes) {
      if (elapsed % period < s_onMs) setRgb(scale(s_br), scale(s_bg), scale(s_bb));
      else setRgb(0, 0, 0);
      return;
    }
    s_blinking = false;
  }

  switch (s_mode) {
    case Mode::Idle: {
      // Треугольная «волна» с периодом 4 с, максимум — 1/4 яркости
      const uint32_t p = now % 4000;
      const uint32_t tri = p < 2000 ? p : 4000 - p;  // 0..2000
      setRgb(0, 0, (uint8_t)(tri * scale(255) / 4 / 2000));
      break;
    }
    case Mode::Listening: {
      uint8_t r, g, b;
      listeningColor(now, r, g, b);
      setRgb(r, g, b);
      break;
    }
    case Mode::Recording:
      setRgb(scale(255), 0, 0);
      break;
    case Mode::Setup: {
      const uint32_t p = now % 3000;
      const uint32_t tri = p < 1500 ? p : 3000 - p;  // 0..1500
      const uint8_t v = (uint8_t)(40 + tri * (scale(255) - 40) / 1500);
      setRgb(v, v * 2 / 5, 0);
      break;
    }
  }
}
