#include "audio_out.h"

#include <atomic>

#include "config.h"
#include "driver/i2s_std.h"
#include "hal/gpio_ll.h"
#include "log.h"

namespace {

struct Tone {
  uint16_t freq;
  uint16_t ms;
};

constexpr size_t CHUNK = 256;      // стерео-кадров за один write
constexpr uint32_t TAIL_MS = 250;  // «эхо» после окончания звука

i2s_chan_handle_t s_tx = nullptr;
QueueHandle_t s_queue = nullptr;
std::atomic<int> s_pending{0};
std::atomic<uint32_t> s_quietAt{0};

void writeTone(const Tone &t) {
  static int16_t buf[CHUNK * 2];
  const size_t total = (size_t)SPK_SAMPLE_RATE * t.ms / 1000;
  const size_t fade = SPK_SAMPLE_RATE * 5 / 1000;  // 5 мс, чтобы не щёлкало
  const float amp = 32767.0f * SPK_VOLUME;
  const float inc = 2.0f * PI * t.freq / SPK_SAMPLE_RATE;
  float phase = 0.0f;

  for (size_t i = 0; i < total;) {
    const size_t n = min(CHUNK, total - i);
    for (size_t k = 0; k < n; k++) {
      const size_t idx = i + k;
      float env = 1.0f;
      if (idx < fade) env = (float)idx / fade;
      else if (total - idx < fade) env = (float)(total - idx) / fade;

      const int16_t s = t.freq ? (int16_t)(sinf(phase) * amp * env) : 0;
      phase += inc;
      if (phase > 2.0f * PI) phase -= 2.0f * PI;
      buf[2 * k] = s;      // левый канал
      buf[2 * k + 1] = s;  // правый канал
    }
    size_t written = 0;
    i2s_channel_write(s_tx, buf, n * 2 * sizeof(int16_t), &written, portMAX_DELAY);
    i += n;
  }
}

void speakerTask(void *) {
  Tone t;
  for (;;) {
    if (xQueueReceive(s_queue, &t, portMAX_DELAY) != pdTRUE) continue;
    writeTone(t);
    if (--s_pending == 0) s_quietAt = millis() + TAIL_MS;
  }
}

}  // namespace

bool AudioOut::begin() {
  s_queue = xQueueCreate(16, sizeof(Tone));

  i2s_chan_config_t chanCfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
  chanCfg.dma_desc_num = 4;
  chanCfg.dma_frame_num = CHUNK;
  chanCfg.auto_clear = true;  // при пустой очереди выдаём тишину, а не повтор буфера
  if (i2s_new_channel(&chanCfg, &s_tx, nullptr) != ESP_OK) {
    Console::printf("[SPK] i2s_new_channel failed\n");
    return false;
  }

  i2s_std_config_t stdCfg = {
      .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SPK_SAMPLE_RATE),
      .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
      .gpio_cfg =
          {
              .mclk = I2S_GPIO_UNUSED,
              .bclk = (gpio_num_t)SPK_BCLK_PIN,
              .ws = (gpio_num_t)SPK_LRC_PIN,
              .dout = (gpio_num_t)SPK_DIN_PIN,
              .din = I2S_GPIO_UNUSED,
              .invert_flags = {.mclk_inv = false, .bclk_inv = false, .ws_inv = false},
          },
  };

  if (i2s_channel_init_std_mode(s_tx, &stdCfg) != ESP_OK || i2s_channel_enable(s_tx) != ESP_OK) {
    Console::printf("[SPK] не удалось запустить I2S\n");
    return false;
  }

  xTaskCreatePinnedToCore(speakerTask, "spk", 4096, nullptr, 8, nullptr, 0);
  Console::printf("[SPK] MAX98357 x2: BCLK=%d LRC=%d DIN=%d\n", SPK_BCLK_PIN, SPK_LRC_PIN, SPK_DIN_PIN);
  return true;
}

void AudioOut::tone(uint16_t freqHz, uint16_t ms) {
  if (!s_queue) return;
  Tone t{freqHz, ms};
  s_pending++;
  if (xQueueSend(s_queue, &t, 0) != pdTRUE) s_pending--;
}

bool AudioOut::isBusy() {
  return s_pending.load() > 0 || (int32_t)(millis() - s_quietAt.load()) < 0;
}

void AudioOut::playStartup() {
  tone(523, 90);
  tone(659, 90);
  tone(784, 140);
}

void AudioOut::playWake() {
  tone(880, 70);
  tone(0, 30);
  tone(1320, 110);
}

void AudioOut::playOk() { tone(1320, 90); }

void AudioOut::playTimeout() {
  tone(660, 90);
  tone(0, 30);
  tone(440, 140);
}

void AudioOut::playError() { tone(220, 300); }

void AudioOut::selfTest() {
  static const int pins[3] = {SPK_BCLK_PIN, SPK_LRC_PIN, SPK_DIN_PIN};
  static const char *const names[3] = {"BCLK", "LRC", "DIN"};
  // Включаем входной буфер на пинах I2S, чтобы читать реальный уровень на ножке,
  // не трогая вывод сигнала периферией I2S.
  for (int p : pins) gpio_ll_input_enable(&GPIO, p);

  Console::printf("[SPK] тест: тон 1000 Гц, 3 с. Слушайте динамики…\n");
  tone(1000, 3000);
  delay(300);

  uint32_t toggles[3] = {0, 0, 0};
  int last[3];
  for (int i = 0; i < 3; i++) last[i] = gpio_ll_get_level(&GPIO, pins[i]);
  for (int n = 0; n < 300000; n++) {
    for (int i = 0; i < 3; i++) {
      const int v = gpio_ll_get_level(&GPIO, pins[i]);
      if (v != last[i]) {
        toggles[i]++;
        last[i] = v;
      }
    }
  }

  bool ok = true;
  for (int i = 0; i < 3; i++) {
    const bool alive = toggles[i] > 100;
    ok &= alive;
    Console::printf("[SPK]   %-4s GPIO%-2d: %6lu переключений  %s\n", names[i], pins[i], (unsigned long)toggles[i],
                alive ? "OK" : "НЕТ СИГНАЛА (замыкание на GND/3V3 или пин не тот)");
  }
  Console::printf(ok ? "[SPK] сигналы I2S на пинах есть. Если звука нет — проверьте питание VIN/GND усилителей, "
                   "пин SD и подключение динамиков\n"
                 : "[SPK] на части пинов нет сигнала — проверьте провода к этим пинам\n");
}
