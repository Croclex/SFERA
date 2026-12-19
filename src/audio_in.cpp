#include "audio_in.h"

#include <atomic>

#include "aec.h"
#include "config.h"
#include "driver/i2s_std.h"
#include "log.h"

static constexpr size_t RING_SAMPLES = AUDIO_SAMPLE_RATE * AUDIO_RING_SECONDS;
static constexpr size_t DMA_FRAMES = 256;

static i2s_chan_handle_t s_rx = nullptr;
static int16_t *s_ring = nullptr;      // после AEC — его читают детектор и запись фразы
static int16_t *s_raw = nullptr;       // как с микрофона — для замера задержки AEC
static std::atomic<uint32_t> s_written{0};
static std::atomic<uint32_t> s_rawWritten{0};
static std::atomic<int16_t> s_peak{0};

static void micTask(void *) {
  static int32_t raw[DMA_FRAMES];
  static int16_t mono[DMA_FRAMES];
  static int16_t out[DMA_FRAMES + 1024];  // + кадр AEC
  // Простой фильтр высоких частот: убирает постоянную составляющую INMP441
  float prevIn = 0.0f, prevOut = 0.0f;

  for (;;) {
    size_t bytes = 0;
    if (i2s_channel_read(s_rx, raw, sizeof(raw), &bytes, portMAX_DELAY) != ESP_OK) {
      continue;
    }
    const size_t n = bytes / sizeof(int32_t);
    const uint32_t rw = s_rawWritten.load(std::memory_order_relaxed);
    int16_t blockPeak = 0;

    for (size_t i = 0; i < n; i++) {
      const float x = (float)(raw[i] >> MIC_SHIFT);
      const float y = x - prevIn + 0.995f * prevOut;
      prevIn = x;
      prevOut = y;

      int32_t s = (int32_t)y;
      if (s > 32767) s = 32767;
      if (s < -32768) s = -32768;

      mono[i] = (int16_t)s;
      s_raw[(rw + i) % RING_SAMPLES] = (int16_t)s;
      const int16_t a = (int16_t)(s < 0 ? (s == -32768 ? 32767 : -s) : s);
      if (a > blockPeak) blockPeak = a;
    }
    s_peak.store(blockPeak, std::memory_order_relaxed);
    s_rawWritten.store(rw + n, std::memory_order_release);

    // Подавление эха: звук для детектора и записи фразы — без голоса колонки
    const size_t m = Aec::process(mono, n, rw, out);
    const uint32_t w = s_written.load(std::memory_order_relaxed);
    for (size_t i = 0; i < m; i++) s_ring[(w + i) % RING_SAMPLES] = out[i];
    s_written.store(w + m, std::memory_order_release);
  }
}

bool AudioIn::begin() {
  s_ring = static_cast<int16_t *>(ps_calloc(RING_SAMPLES, sizeof(int16_t)));
  s_raw = static_cast<int16_t *>(ps_calloc(RING_SAMPLES, sizeof(int16_t)));
  if (!s_ring || !s_raw) {
    Console::printf("[MIC] нет памяти под кольцевой буфер\n");
    return false;
  }

  i2s_chan_config_t chanCfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
  chanCfg.dma_desc_num = 6;
  chanCfg.dma_frame_num = DMA_FRAMES;
  if (i2s_new_channel(&chanCfg, nullptr, &s_rx) != ESP_OK) {
    Console::printf("[MIC] i2s_new_channel failed\n");
    return false;
  }

  i2s_std_config_t stdCfg = {
      .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE),
      .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO),
      .gpio_cfg =
          {
              .mclk = I2S_GPIO_UNUSED,
              .bclk = (gpio_num_t)MIC_SCK_PIN,
              .ws = (gpio_num_t)MIC_WS_PIN,
              .dout = I2S_GPIO_UNUSED,
              .din = (gpio_num_t)MIC_SD_PIN,
              .invert_flags = {.mclk_inv = false, .bclk_inv = false, .ws_inv = false},
          },
  };
  // INMP441 с L/R → GND передаёт данные в левом слоте
  stdCfg.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;

  if (i2s_channel_init_std_mode(s_rx, &stdCfg) != ESP_OK || i2s_channel_enable(s_rx) != ESP_OK) {
    Console::printf("[MIC] не удалось запустить I2S\n");
    return false;
  }

  xTaskCreatePinnedToCore(micTask, "mic", 8192, nullptr, 10, nullptr, 0);  // AEC — заметный стек
  Console::printf("[MIC] INMP441: SCK=%d WS=%d SD=%d, %d Hz\n", MIC_SCK_PIN, MIC_WS_PIN, MIC_SD_PIN,
              AUDIO_SAMPLE_RATE);
  return true;
}

uint32_t AudioIn::position() { return s_written.load(std::memory_order_acquire); }

uint32_t AudioIn::rawPosition() { return s_rawWritten.load(std::memory_order_acquire); }

bool AudioIn::readRaw(uint32_t pos, int16_t *dst, size_t n) {
  const uint32_t w = s_rawWritten.load(std::memory_order_acquire);
  if ((int32_t)(pos + n - w) > 0 || w - pos > RING_SAMPLES - DMA_FRAMES) return false;
  for (size_t i = 0; i < n; i++) dst[i] = s_raw[(pos + i) % RING_SAMPLES];
  return true;
}

int16_t AudioIn::peak() { return s_peak.load(std::memory_order_relaxed); }

bool AudioIn::read(uint32_t &cursor, int16_t *dst, size_t n, uint32_t timeoutMs) {
  const uint32_t start = millis();
  for (;;) {
    const uint32_t w = s_written.load(std::memory_order_acquire);
    uint32_t avail = w - cursor;

    if (avail > RING_SAMPLES - DMA_FRAMES) {
      // Отстали: перескакиваем на свежие данные
      cursor = w - n;
      avail = n;
    }
    if (avail >= n) break;

    if (timeoutMs != UINT32_MAX && millis() - start >= timeoutMs) return false;
    vTaskDelay(pdMS_TO_TICKS(5));
  }

  for (size_t i = 0; i < n; i++) {
    dst[i] = s_ring[(cursor + i) % RING_SAMPLES];
  }
  cursor += n;
  return true;
}
