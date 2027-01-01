#include "detector.h"

#include <atomic>

#include "alarms.h"
#include "audio_in.h"
#include "config.h"
#include "log.h"
#include "quiet_window.h"
#include "ring_speech.h"

// Нужно задать до подключения библиотеки Edge Impulse
#define EI_CLASSIFIER_SLICES_PER_MODEL_WINDOW DETECT_SLICES_PER_WINDOW
#include "ei_model.h"  // генерируется scripts/ei_detect.py

namespace {
QueueHandle_t s_events = nullptr;
std::atomic<bool> s_paused{false};
std::atomic<bool> s_debug{false};
std::atomic<uint32_t> s_processedPos{0};

// История шагов модели: конец окна и оценка класса noise. По ней Assistant
// решает, была ли во фразе речь или только фон.
struct Step {
  uint32_t endPos;
  float noise;
};
constexpr size_t kSteps = 64;  // 32 с при шаге 500 мс
Step s_steps[kSteps];
size_t s_stepNext = 0;
SemaphoreHandle_t s_stepMutex = nullptr;

void post(const char *label, float confidence, bool simulated, uint32_t pos = 0) {
  if (!s_events) return;
  DetectionEvent ev{};
  strlcpy(ev.label, label, sizeof(ev.label));
  ev.confidence = confidence;
  ev.simulated = simulated;
  ev.pos = pos;
  xQueueSend(s_events, &ev, 0);
}
}  // namespace

#if SFERA_USE_EI

namespace {
int16_t s_slice[EI_CLASSIFIER_SLICE_SIZE];

int getSliceData(size_t offset, size_t length, float *out) {
  numpy::int16_to_float(&s_slice[offset], out, length);
  return 0;
}

bool isIgnored(const char *label) {
  static const char *const ignored[] = IGNORED_LABELS;
  for (const char *l : ignored) {
    if (strcmp(label, l) == 0) return true;
  }
  return false;
}

// --- Запись звука срабатываний (для сбора ложных срабатываний) ---------------
std::atomic<uint32_t> s_ignoreBefore{0};  // 0 — писка звонка не было

struct Capture {
  int16_t *pcm;  // окно модели, EI_CLASSIFIER_RAW_SAMPLE_COUNT сэмплов
  char label[32];
  float confidence;
  uint32_t ms;
  bool used;
};
Capture s_captures[TRIGGER_CAPTURE_SLOTS];
size_t s_captureNext = 0;
SemaphoreHandle_t s_captureMutex = nullptr;

void captureWindow(uint32_t cursor, const char *label, float conf) {
  Capture &c = s_captures[s_captureNext];
  if (!c.pcm) c.pcm = static_cast<int16_t *>(ps_malloc(EI_CLASSIFIER_RAW_SAMPLE_COUNT * sizeof(int16_t)));
  if (!c.pcm) return;
  // Во время выгрузки не ждём: распознавание не должно отставать от микрофона
  if (xSemaphoreTake(s_captureMutex, 0) != pdTRUE) return;
  uint32_t from = cursor - EI_CLASSIFIER_RAW_SAMPLE_COUNT;  // окно, по которому сработала модель
  AudioIn::read(from, c.pcm, EI_CLASSIFIER_RAW_SAMPLE_COUNT, 0);
  strlcpy(c.label, label, sizeof(c.label));
  c.confidence = conf;
  c.ms = millis();
  c.used = true;
  s_captureNext = (s_captureNext + 1) % TRIGGER_CAPTURE_SLOTS;
  xSemaphoreGive(s_captureMutex);
}

// Звук окна модели, которое кончается на cursor; nullptr — его уже нет.
// Только для задачи детектора: буфер один
const int16_t *windowAudio(uint32_t cursor) {
  static int16_t *window = nullptr;
  if (!window) window = static_cast<int16_t *>(ps_malloc(EI_CLASSIFIER_RAW_SAMPLE_COUNT * sizeof(int16_t)));
  uint32_t from = cursor - EI_CLASSIFIER_RAW_SAMPLE_COUNT;
  if (!window || !AudioIn::read(from, window, EI_CLASSIFIER_RAW_SAMPLE_COUNT, 0)) return nullptr;
  return window;
}

// В окне писк звонка до позиции ringEnd. Сказали ли что-нибудь после него
bool spokeAfterRing(uint32_t cursor, uint32_t ringEnd) {
  if ((int32_t)(cursor - ringEnd) <= 0) return false;  // писк ещё звучит
  const int16_t *window = windowAudio(cursor);
  return window && speechAfterRing(window, EI_CLASSIFIER_RAW_SAMPLE_COUNT,
                                   ringEnd - (cursor - EI_CLASSIFIER_RAW_SAMPLE_COUNT));
}

// Громкость окна; не прочиталось — считаем громким, чтобы не потерять команду
float loudness(uint32_t cursor) {
  const int16_t *window = windowAudio(cursor);
  return window ? windowLoudness(window, EI_CLASSIFIER_RAW_SAMPLE_COUNT) : QUIET_WINDOW_RMS;
}

void detectorTask(void *) {
  run_classifier_init();
  uint32_t cursor = AudioIn::position();
  uint32_t lastEventMs = 0;
  char lastLabel[32] = "";
  uint32_t labelLastMs[EI_CLASSIFIER_LABEL_COUNT] = {};
  uint32_t captureLastMs[EI_CLASSIFIER_LABEL_COUNT] = {};
  uint8_t streak[EI_CLASSIFIER_LABEL_COUNT] = {};  // сколько шагов подряд метка выше порога
  bool wasPaused = false;

  for (;;) {
    AudioIn::read(cursor, s_slice, EI_CLASSIFIER_SLICE_SIZE);

    if (s_paused) {
      wasPaused = true;
      continue;
    }
    if (wasPaused) {
      // После паузы сбрасываем скользящее окно, чтобы не смешивать старый звук
      run_classifier_init();
      wasPaused = false;
    }

    signal_t signal;
    signal.total_length = EI_CLASSIFIER_SLICE_SIZE;
    signal.get_data = &getSliceData;
    ei_impulse_result_t result = {};

    const EI_IMPULSE_ERROR err = run_classifier_continuous(&signal, &result, false);
    // Отдать ядро задачам ниже приоритетом: если распознавание отстаёт от
    // микрофона, AudioIn::read не ждёт, и без паузы задача крутится без
    // перерыва — срабатывает сторожевой таймер
    vTaskDelay(1);
    if (err != EI_IMPULSE_OK) {
      Console::printf("[EI] ошибка классификатора: %d\n", (int)err);
      continue;
    }

    size_t best = 0;
    for (size_t i = 1; i < EI_CLASSIFIER_LABEL_COUNT; i++) {
      if (result.classification[i].value > result.classification[best].value) best = i;
    }
    const char *label = result.classification[best].label;
    const float conf = result.classification[best].value;
    const uint32_t now = millis();

    float noise = 0;
    for (size_t i = 0; i < EI_CLASSIFIER_LABEL_COUNT; i++) {
      if (!strcmp(result.classification[i].label, "noise")) noise = result.classification[i].value;
    }
    xSemaphoreTake(s_stepMutex, portMAX_DELAY);
    s_steps[s_stepNext] = {cursor, noise};
    s_stepNext = (s_stepNext + 1) % kSteps;
    xSemaphoreGive(s_stepMutex);

    if (s_debug) {
      // Отставание от микрофона: если растёт до размера буфера, инференс не успевает
      const uint32_t lagMs = (AudioIn::position() - cursor) * 1000 / AUDIO_SAMPLE_RATE;
      // Строка целиком под замком: 17 классов не влезают в буфер Console::printf
      Console::lock();
      Serial.printf("[DBG] dsp %3d мс, nn %3d мс, lag %4lu мс |", result.timing.dsp,
                    result.timing.classification, (unsigned long)lagMs);
      for (size_t i = 0; i < EI_CLASSIFIER_LABEL_COUNT; i++) {
        Serial.printf(" %s %.2f", result.classification[i].label, result.classification[i].value);
      }
      Serial.print("\n");
      Console::unlock();
    }

    // Каждый всплеск выше порога сохраняем для выгрузки (`trig`), даже если он
    // не станет событием: в тихой сессии с фоном это готовые примеры unknown
    if (conf >= DETECT_THRESHOLD && !isIgnored(label) &&
        (captureLastMs[best] == 0 || now - captureLastMs[best] >= DETECT_SAME_COOLDOWN_MS)) {
      captureLastMs[best] = now;
      captureWindow(cursor, label, conf);
    }

    // Подтверждение: метка должна держаться выше порога несколько шагов подряд
    // (WAKE_CONFIRM_STEPS). Работает, только если модель держит оценку на
    // соседних шагах.
    const bool isWake = strcmp(label, WAKE_LABEL) == 0;
    const float threshold = isWake ? WAKE_THRESHOLD : DETECT_THRESHOLD;
    for (size_t i = 0; i < EI_CLASSIFIER_LABEL_COUNT; i++) {
      if (i == best && conf >= threshold) {
        if (streak[i] < 255) streak[i]++;
      } else {
        streak[i] = 0;
      }
    }
    const uint8_t need = isWake ? WAKE_CONFIRM_STEPS : 1;
    if (conf >= threshold && !isIgnored(label) && streak[best] == need - 1 && need > 1) {
      Console::printf("[EI] '%s' %.2f — жду подтверждения на следующем шаге\n", label, conf);
    }

    // Писк звонка в окне: команду не засчитываем и паузу после неё не
    // начинаем, иначе настоящее «Стоп» следом было бы отброшено
    uint32_t ignore = s_ignoreBefore.load();
    bool ringInWindow = false;
    if (ignore) {
      ringInWindow = (int32_t)(cursor - EI_CLASSIFIER_RAW_SAMPLE_COUNT - ignore) < 0;
      if (!ringInWindow) s_ignoreBefore.compare_exchange_strong(ignore, 0);
    }
    // После писка прозвучало громкое слово — это сказал человек
    if (ringInWindow && !isWake && conf >= threshold && !isIgnored(label) &&
        !(conf >= RING_SPEECH_CONF && spokeAfterRing(cursor, ignore))) {
      Console::printf("[EI] '%s' %.2f пропущено: в окне писк звонка\n", label, conf);
      s_processedPos = cursor;
      continue;
    }

    // Команда в тишине — выдумка модели. Паузу после неё тоже не начинаем.
    // Звонок не трогаем: пусть лучше замолчит зря, чем не услышит «Стоп»
    if (!isWake && conf >= threshold && !isIgnored(label) && !Alarms::ringing()) {
      const float level = loudness(cursor);
      if (level < QUIET_WINDOW_RMS) {
        Console::printf("[EI] '%s' %.2f пропущено: слишком тихо (%.0f)\n", label, conf, level);
        s_processedPos = cursor;
        continue;
      }
    }

    if (conf >= threshold && !isIgnored(label) && streak[best] >= need) {
      // Пауза своя для каждой метки: хвост фразы в окне не должен срабатывать
      // повторно, даже если между ними была другая метка (wake → команда → wake)
      const bool sameReady = labelLastMs[best] == 0 || now - labelLastMs[best] >= DETECT_SAME_COOLDOWN_MS;
      const bool anyReady = lastEventMs == 0 || now - lastEventMs >= DETECT_OTHER_COOLDOWN_MS;
      if (sameReady && anyReady) {
        lastEventMs = now;
        labelLastMs[best] = now;
        strlcpy(lastLabel, label, sizeof(lastLabel));
        post(label, conf, false, cursor);
      } else if (sameReady) {
        Console::printf("[EI] '%s' %.2f отброшено: пауза после '%s'\n", label, conf, lastLabel);
      }
    }
    // После событий этого шага: Assistant решает по фразе, когда звук прошёл
    // через модель, — событие о команде к этому моменту уже в очереди
    s_processedPos = cursor;
  }
}
}  // namespace

void Detector::ignoreCommandsBefore(uint32_t pos) { s_ignoreBefore = pos ? pos : 1; }

void Detector::dropCaptures() {
  xSemaphoreTake(s_captureMutex, portMAX_DELAY);
  size_t n = 0;
  for (Capture &c : s_captures) {
    if (c.used) n++;
    c.used = false;
  }
  xSemaphoreGive(s_captureMutex);
  Console::printf("[TRG] удалено срабатываний: %u\n", (unsigned)n);
}

void Detector::dumpCaptures(bool clear) {
  xSemaphoreTake(s_captureMutex, portMAX_DELAY);
  Console::beginTransfer();
  for (size_t k = 0; k < TRIGGER_CAPTURE_SLOTS; k++) {
    // от старых к новым
    Capture &c = s_captures[(s_captureNext + k) % TRIGGER_CAPTURE_SLOTS];
    if (!c.used) continue;
    const size_t bytes = EI_CLASSIFIER_RAW_SAMPLE_COUNT * sizeof(int16_t);
    Serial.printf("#TRG %s %.2f %lu %u\n", c.label, c.confidence, (unsigned long)c.ms, (unsigned)bytes);
    Serial.write(reinterpret_cast<const uint8_t *>(c.pcm), bytes);
    Serial.print("\n");
    if (clear) c.used = false;
  }
  Serial.print("#TRGEND\n");
  Console::endTransfer();
  xSemaphoreGive(s_captureMutex);
}

bool Detector::begin(QueueHandle_t events) {
  s_events = events;
  s_captureMutex = xSemaphoreCreateMutex();
  s_stepMutex = xSemaphoreCreateMutex();
  Console::printf("[EI] модель: %s, окно %d мс, срез %d сэмплов, %d классов\n", EI_CLASSIFIER_PROJECT_NAME,
              (int)(EI_CLASSIFIER_RAW_SAMPLE_COUNT * 1000 / EI_CLASSIFIER_FREQUENCY), (int)EI_CLASSIFIER_SLICE_SIZE,
              (int)EI_CLASSIFIER_LABEL_COUNT);
  if (EI_CLASSIFIER_FREQUENCY != AUDIO_SAMPLE_RATE) {
    Console::printf("[EI] ВНИМАНИЕ: модель обучена на %d Гц, а микрофон даёт %d Гц\n", (int)EI_CLASSIFIER_FREQUENCY,
                AUDIO_SAMPLE_RATE);
  }
  printLabels();
  // Ядро 0 (рядом с микрофоном и динамиком, они почти всё время ждут I2S):
  // шаг модели занимает ~280 мс без пауз, и на ядре 1 он задерживал loop(),
  // а с ним реакцию на wake word
  // Ядро 1: на ядре 0 работает Wi-Fi. Вместе они не укладывались в ядро во
  // время подключения к сети, и плата перезагружалась по сторожевому таймеру.
  // Приоритет 1, как у loop(): расчёт (до 400 мс на шаг) делит ядро с loop()
  // по очереди, а не держит его целиком; светодиод и сервер выше приоритетом.
  xTaskCreatePinnedToCore(detectorTask, "detector", 16384, nullptr, 1, nullptr, 1);
  return true;
}

bool Detector::hasModel() { return true; }

bool Detector::isNoise(uint32_t from, uint32_t to) {
  const uint32_t window = EI_CLASSIFIER_RAW_SAMPLE_COUNT;
  bool any = false, noise = true;
  xSemaphoreTake(s_stepMutex, portMAX_DELAY);
  for (const Step &s : s_steps) {
    if (!s.endPos) continue;
    // окно [endPos - window, endPos) задевает [from, to) (со знаком: счётчик
    // позиций AudioIn переполняется)
    if ((int32_t)(s.endPos - from) <= 0 || (int32_t)(s.endPos - window - to) >= 0) continue;
    any = true;
    if (s.noise < NOISE_DROP_SCORE) noise = false;
  }
  xSemaphoreGive(s_stepMutex);
  return any && noise;
}

namespace {
const int16_t *s_clip = nullptr;
int getClipData(size_t offset, size_t length, float *out) {
  numpy::int16_to_float(&s_clip[offset], out, length);
  return 0;
}
}  // namespace

void Detector::classifyClip(const int16_t *samples, size_t n) {
  // Модель одна на две задачи: останавливаем потоковое распознавание
  s_paused = true;
  vTaskDelay(pdMS_TO_TICKS(700));

  int16_t *buf = static_cast<int16_t *>(ps_calloc(EI_CLASSIFIER_RAW_SAMPLE_COUNT, sizeof(int16_t)));
  if (!buf) {
    Console::printf("#CLS ERR нет памяти\n");
    s_paused = false;
    return;
  }
  memcpy(buf, samples, min(n, (size_t)EI_CLASSIFIER_RAW_SAMPLE_COUNT) * sizeof(int16_t));
  s_clip = buf;

  signal_t signal;
  signal.total_length = EI_CLASSIFIER_RAW_SAMPLE_COUNT;
  signal.get_data = &getClipData;
  ei_impulse_result_t result = {};
  const EI_IMPULSE_ERROR err = run_classifier(&signal, &result, false);

  if (err != EI_IMPULSE_OK) {
    Console::printf("#CLS ERR %d\n", (int)err);
  } else {
    // Строка целиком под замком: 17 классов не влезают в буфер Console::printf
    Console::lock();
    Serial.printf("#TIME dsp %d мс, nn %d мс\n", result.timing.dsp, result.timing.classification);
    Serial.print("#CLS");
    for (size_t i = 0; i < EI_CLASSIFIER_LABEL_COUNT; i++) {
      Serial.printf(" %s=%.3f", result.classification[i].label, result.classification[i].value);
    }
    Serial.print("\n");
    Console::unlock();
  }

  free(buf);
  s_clip = nullptr;
  s_paused = false;
}

void Detector::printLabels() {
  Console::printf("[EI] классы:");
  for (size_t i = 0; i < EI_CLASSIFIER_LABEL_COUNT; i++) {
    Console::printf(" %s", ei_classifier_inferencing_categories[i]);
  }
  Console::printf("\n");
}

#else  // !SFERA_USE_EI

bool Detector::begin(QueueHandle_t events) {
  s_events = events;
  Console::printf("[EI] модели нет: ТЕСТОВЫЙ РЕЖИМ. События подаются командами `wake` и `cmd <метка>`\n");
  return true;
}

bool Detector::hasModel() { return false; }

bool Detector::isNoise(uint32_t, uint32_t) { return false; }

void Detector::printLabels() { Console::printf("[EI] модели нет\n"); }

void Detector::classifyClip(const int16_t *, size_t) { Console::printf("#CLS ERR модели нет\n"); }

void Detector::dumpCaptures(bool) { Console::printf("#TRGEND\n"); }

void Detector::dropCaptures() {}
void Detector::ignoreCommandsBefore(uint32_t) {}

#endif

void Detector::setPaused(bool paused) { s_paused = paused; }

uint32_t Detector::processedPos() { return s_processedPos.load(); }

void Detector::setDebug(bool on) { s_debug = on; }

bool Detector::toggleDebug() {
  s_debug = !s_debug;
  return s_debug;
}

void Detector::inject(const char *label) { post(label, 1.0f, true); }
