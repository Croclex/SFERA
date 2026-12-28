#include "audio_out.h"

#include <LittleFS.h>

#include <atomic>

#include "aec.h"
#include "config.h"
#include "driver/i2s_std.h"
#include "hal/gpio_ll.h"
#include "log.h"
#include "mulaw.h"

namespace {

// Элемент очереди: тон, файл или PCM в памяти
struct Item {
  uint16_t freq;     // тон: частота (0 — пауза)
  uint16_t ms;       // тон: длительность
  char path[32];     // файл: путь в LittleFS
  int16_t *pcm;      // буфер: PCM моно (освобождается после проигрывания)
  uint32_t samples;  // буфер: число сэмплов
  AudioStream *stream;  // голос, который ещё скачивается
};

constexpr size_t CHUNK = 256;      // стерео-кадров за один write
constexpr uint32_t TAIL_MS = 250;  // «эхо» после окончания звука

i2s_chan_handle_t s_tx = nullptr;
QueueHandle_t s_queue = nullptr;
std::atomic<int> s_pending{0};
std::atomic<uint32_t> s_quietAt{0};
std::atomic<bool> s_abort{false};
std::atomic<bool> s_liveOn{false};  // сейчас играет радио
// Радио — фоновый слой: подмешивается под любой звук очереди (сигналы, голос,
// звонок), а не встаёт в очередь. s_bgNew — поток от playLive, его забирает
// задача динамиков; s_bg — текущий (только задача динамиков)
std::atomic<LiveStream *> s_bgNew{nullptr};
LiveStream *s_bg = nullptr;
bool s_bgBuffering = true;
uint32_t s_bgWaits = 0;
std::atomic<bool> s_duckWant{false};  // Assistant: колонка слушает — радио тише
bool s_fgActive = false;              // играет звук из очереди — тоже тише
float s_duck = 0.0f;                  // 0 — обычный звук, 1 — приглушён
float s_lp1 = 0.0f, s_lp2 = 0.0f;     // фильтр нижних частот, два звена
// Общий множитель громкости 0…1 (из шага, см. VOLUME_CURVE). Не std::atomic<float>: в этой
// сборке он отдавал неверное значение и колонка молчала, хотя данные на DIN
// шли. Запись выровненного 32-битного float на Xtensa и так атомарна.
volatile float s_gain = 0.59f;

// Забрать новый поток радио от playLive; старый (другая станция) бросить
void adoptBg() {
  LiveStream *n = s_bgNew.exchange(nullptr);
  if (!n) return;
  if (s_bg) s_bg->drop();
  s_bg = n;
  s_bgBuffering = true;
  s_bgWaits = 0;
}

void dropBg() {
  if (!s_bg) return;
  if (s_bgWaits) Console::printf("[SPK] радио: поток не успевал %lu раз\n", (unsigned long)s_bgWaits);
  s_bg->drop();
  s_bg = nullptr;
  s_liveOn = false;
}

// Подмешать радио в стерео-буфер. Приглушение плавное: громкость и доля
// фильтрованного сигнала меняются от отсчёта к отсчёту
void mixBg(int16_t *buf, size_t frames) {
  adoptBg();
  if (!s_bg) return;
  LiveStream *st = s_bg;
  if (st->cut.load() || (st->closed.load() && !st->available())) {
    dropBg();
    return;
  }
  const uint32_t prebuf = (uint32_t)SPK_SAMPLE_RATE * RADIO_PREBUFFER_MS / 1000;
  const uint32_t avail = st->available();
  if (s_bgBuffering) {
    if (!st->closed.load() && avail < prebuf) return;  // копим запас, пока тишина
    s_bgBuffering = false;
  }
  if (!avail) {  // поток не успевает — снова набрать запас
    s_bgBuffering = true;
    s_bgWaits++;
    return;
  }
  s_liveOn = true;
  static int16_t mono[CHUNK];
  const size_t n = st->read(mono, min(frames, CHUNK));

  const float target = (s_duckWant.load() || s_fgActive) ? 1.0f : 0.0f;
  const float step = (float)n * 1000.0f / SPK_SAMPLE_RATE / RADIO_DUCK_FADE_MS;
  const float d0 = s_duck;
  const float d1 = target > d0 ? min(target, d0 + step) : max(target, d0 - step);
  s_duck = d1;
  static const float a = 1.0f - expf(-2.0f * PI * RADIO_DUCK_CUTOFF_HZ / SPK_SAMPLE_RATE);
  const float vol = s_gain;
  for (size_t k = 0; k < n; k++) {
    const float x = mono[k];
    s_lp1 += a * (x - s_lp1);
    s_lp2 += a * (s_lp1 - s_lp2);
    const float d = d0 + (d1 - d0) * k / n;
    const float g = vol * (1.0f - d * (1.0f - RADIO_DUCK_GAIN));
    const float y = (x * (1.0f - d) + s_lp2 * d) * g;
    for (int c = 0; c < 2; c++) {
      const int32_t v = buf[2 * k + c] + (int32_t)y;
      buf[2 * k + c] = (int16_t)constrain(v, -32768, 32767);
    }
  }
}

void writeStereo(int16_t *buf, size_t frames) {
  mixBg(buf, frames);
  size_t written = 0;
  i2s_channel_write(s_tx, buf, frames * 2 * sizeof(int16_t), &written, portMAX_DELAY);
  Aec::pushRef(buf, frames);  // опорный сигнал для подавления эха
}

void writeTone(const Item &t) {
  static int16_t buf[CHUNK * 2];
  const size_t total = (size_t)SPK_SAMPLE_RATE * t.ms / 1000;
  const size_t fade = SPK_SAMPLE_RATE * 5 / 1000;  // 5 мс, чтобы не щёлкало
  const float amp = 32767.0f * s_gain * TONE_LEVEL;
  const float inc = 2.0f * PI * t.freq / SPK_SAMPLE_RATE;
  float phase = 0.0f;

  for (size_t i = 0; i < total && !s_abort;) {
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
    writeStereo(buf, n);
    i += n;
  }
}

void writeFile(const Item &it) {
  static int16_t mono[CHUNK];
  static int16_t buf[CHUNK * 2];
  File f = LittleFS.open(it.path, "r");
  if (!f) {
    Console::printf("[SPK] нет файла %s (загрузите голос: pio run -t uploadfs)\n", it.path);
    return;
  }
  const float gain = s_gain;
  const size_t pathLen = strlen(it.path);
  const bool ulaw = pathLen > 3 && !strcmp(it.path + pathLen - 3, ".ul");
  auto *raw = reinterpret_cast<uint8_t *>(mono);
  while (!s_abort) {
    // µ-law — байт на отсчёт: читаем во вторую половину и разворачиваем на месте
    const int got = ulaw ? f.read(raw + CHUNK, CHUNK) : f.read(raw, sizeof(mono));
    if (got <= 0) break;
    const size_t n = ulaw ? got : got / 2;
    if (ulaw) Mulaw::decodeInPlace(raw, CHUNK, n);
    for (size_t k = 0; k < n; k++) {
      const int16_t s = (int16_t)(mono[k] * gain);
      buf[2 * k] = s;
      buf[2 * k + 1] = s;
    }
    writeStereo(buf, n);
  }
  f.close();
}

void writeBuffer(const Item &it) {
  static int16_t buf[CHUNK * 2];
  const float gain = s_gain;
  for (uint32_t i = 0; i < it.samples && !s_abort;) {
    const size_t n = min<size_t>(CHUNK, it.samples - i);
    for (size_t k = 0; k < n; k++) {
      const int16_t s = (int16_t)(it.pcm[i + k] * gain);
      buf[2 * k] = s;
      buf[2 * k + 1] = s;
    }
    writeStereo(buf, n);
    i += n;
  }
}

// Играет то, что уже пришло. Перед началом и после опустошения буфера ждёт
// запаса STREAM_PREBUFFER_MS (I2S тем временем выдаёт тишину), чтобы голос
// не рвался на каждом пакете.
void writeStream(const Item &it) {
  static int16_t buf[CHUNK * 2];
  AudioStream *st = it.stream;
  const uint32_t prebuf = (uint32_t)SPK_SAMPLE_RATE * STREAM_PREBUFFER_MS / 1000;
  const float gain = s_gain;
  const uint32_t t0 = millis();
  uint32_t i = 0, waits = 0;
  bool buffering = true, started = false;
  while (!s_abort && i < st->capacity) {
    const bool fin = st->done.load();  // сначала done: тогда filled уже окончательное
    const uint32_t avail = st->filled.load();
    if (fin && i >= avail) break;
    if (buffering) {
      if (!fin && avail < st->capacity && avail - i < prebuf) {
        // Пока копится запас — тишина с радио под ней (запись в I2S задаёт темп)
        memset(buf, 0, sizeof(buf));
        writeStereo(buf, CHUNK / 4);
        continue;
      }
      buffering = false;
      if (!started) {
        started = true;
        Console::printf("[SPK] ответ звучит через %lu мс после начала загрузки\n", (unsigned long)(millis() - t0));
      }
    }
    if (i >= avail) {  // загрузка не успевает — снова набрать запас
      buffering = true;
      waits++;
      continue;
    }
    const size_t n = min<size_t>(CHUNK, avail - i);
    for (size_t k = 0; k < n; k++) {
      const int16_t s = (int16_t)(st->pcm[i + k] * gain);
      buf[2 * k] = s;
      buf[2 * k + 1] = s;
    }
    writeStereo(buf, n);
    i += n;
  }
  if (waits) Console::printf("[SPK] загрузка не успевала: %lu пауз в ответе\n", (unsigned long)waits);
}

void speakerTask(void *) {
  Item it;
  static int16_t silence[CHUNK * 2];
  for (;;) {
    // Между звуками пишем радио или тишину без перерыва (запись в I2S задаёт
    // темп): DMA всегда полон, и звук выходит через постоянное время после
    // записи — на этом держится опорный сигнал подавления эха (aec.cpp)
    adoptBg();
    if (xQueueReceive(s_queue, &it, 0) != pdTRUE) {
      s_fgActive = false;
      memset(silence, 0, sizeof(silence));
      writeStereo(silence, CHUNK);
      continue;
    }
    s_abort = false;
    s_fgActive = true;
    if (it.stream) {
      writeStream(it);
      it.stream->drop();
    } else if (it.pcm) {
      writeBuffer(it);
      free(it.pcm);
    } else if (it.path[0]) {
      writeFile(it);
    } else {
      writeTone(it);
    }
    if (--s_pending <= 0) {
      s_pending = 0;
      s_quietAt = millis() + TAIL_MS;
    }
  }
}

bool enqueue(const Item &it) {
  if (!s_queue) return false;
  s_pending++;
  if (xQueueSend(s_queue, &it, 0) != pdTRUE) {
    s_pending--;
    return false;
  }
  return true;
}

}  // namespace

bool AudioOut::begin() {
  s_queue = xQueueCreate(48, sizeof(Item));
  if (!LittleFS.begin(false)) {
    Console::printf("[SPK] LittleFS не смонтирован: голосовых ответов не будет (pio run -t uploadfs)\n");
  }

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
  Item it{freqHz, ms, {0}, nullptr, 0, nullptr};
  enqueue(it);
}

bool AudioOut::playFile(const char *path) {
  Item it{0, 0, {0}, nullptr, 0, nullptr};
  strlcpy(it.path, path, sizeof(it.path));
  return enqueue(it);
}

bool AudioOut::playBuffer(int16_t *pcm, size_t samples) {
  Item it{0, 0, {0}, pcm, (uint32_t)samples, nullptr};
  if (!pcm || !samples || !enqueue(it)) {
    free(pcm);
    return false;
  }
  return true;
}

bool AudioOut::playStream(AudioStream *stream) {
  if (!stream) return false;
  Item it{0, 0, {0}, nullptr, 0, stream};
  if (!enqueue(it)) {
    stream->drop();
    return false;
  }
  return true;
}

bool AudioOut::playLive(LiveStream *live) {
  if (!live) return false;
  LiveStream *old = s_bgNew.exchange(live);
  if (old) old->drop();  // не успел заиграть — уже не нужен
  return true;
}

void AudioOut::duck(bool on) { s_duckWant = on; }

bool AudioOut::liveOn() { return s_liveOn.load(); }

void AudioOut::stop() {
  if (!s_queue) return;
  // Сначала выбрасываем очередь, потом прерываем текущий звук: задача
  // доиграет текущий фрагмент максимум на CHUNK кадров (16 мс)
  Item it;
  while (xQueueReceive(s_queue, &it, 0) == pdTRUE) {
    free(it.pcm);
    if (it.stream) it.stream->drop();
    s_pending--;
  }
  s_abort = true;
}

void AudioOut::setVolume(int step) {
  const float k = (float)constrain(step, 1, VOLUME_STEPS) / VOLUME_STEPS;
  s_gain = powf(k, VOLUME_CURVE);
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
