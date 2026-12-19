#include "aec.h"

#include <ArduinoJson.h>
#include <Preferences.h>
#include <esp_heap_caps.h>

#include <atomic>

#include "audio_in.h"
#include "audio_out.h"
#include "config.h"
#include "esp_aec.h"
#include "log.h"
#include "radio.h"

namespace {

// --- Опорный сигнал: что ушло в динамик ---------------------------------------
// Кольцо в PSRAM, индекс — счётчик отсчётов s_refW. Задача динамиков пишет
// без перерывов (тишину тоже), поэтому отсчёт ref[i] звучит через постоянное
// время после записи. Если она всё же отстала (DMA опустел и играл нули),
// разрыв дописывается нулями — иначе опорный сигнал съехал бы.
constexpr uint32_t REF_SAMPLES = 1 << 16;  // ~4 с
int16_t *s_ref = nullptr;
std::atomic<uint32_t> s_refW{0};
// lag = позиция микрофона − s_refW в момент записи. Минимум — запись при
// полном DMA; он и задаёт соответствие «отсчёт динамика → отсчёт микрофона»
std::atomic<int32_t> s_base{INT32_MAX};
std::atomic<uint32_t> s_gaps{0};  // сколько раз дописывали разрыв

// --- AEC -------------------------------------------------------------------------
aec_handle_t *s_aec = nullptr;
int s_chunk = 0;
int16_t *s_in = nullptr, *s_rf = nullptr, *s_out = nullptr;  // кадр AEC (выровненные)
int s_fill = 0;                // сколько отсчётов микрофона ждут кадра
uint32_t s_inPos = 0;          // позиция микрофона первого из них
std::atomic<bool> s_on{false};
bool s_wasOn = false;          // задача микрофона: AEC работал в прошлом блоке
std::atomic<int32_t> s_delay{-1};  // задержка, отсчёты (сверх s_base); -1 — не замерена
std::atomic<uint32_t> s_procUs{0};  // время одного кадра AEC, мкс (для `aec`)

// Ослабление эха при замере: энергия до и после AEC
std::atomic<bool> s_erleOn{false};
double s_erleIn = 0, s_erleOut = 0;

// --- Замер -----------------------------------------------------------------------
enum class State : uint8_t { Idle, Measuring, Ok, Failed };
std::atomic<uint8_t> s_state{(uint8_t)State::Idle};
char s_error[160] = "";
float s_quality = 0;   // уверенность замера 0…1: насколько пик корреляции выше прочих
float s_erleDb = 0;    // насколько AEC ослабил эхо, дБ
Preferences s_prefs;

constexpr uint32_t MAX_DELAY = AUDIO_SAMPLE_RATE * AEC_MAX_DELAY_MS / 1000;

// Опорный сигнал берём чуть раньше замеренного: фильтр AEC причинный, эхо
// должно попасть в его окно и при дрожании задержки на пару миллисекунд
constexpr int32_t MARGIN = AUDIO_SAMPLE_RATE * AEC_DELAY_MARGIN_MS / 1000;

int32_t refIndexFor(uint32_t micPos) {
  return (int32_t)micPos - s_base.load() - max<int32_t>(0, s_delay.load() - MARGIN);
}

int16_t refAt(int32_t i) {
  const uint32_t w = s_refW.load(std::memory_order_acquire);
  if ((int32_t)(i - w) >= 0 || (int32_t)(w - i) >= (int32_t)REF_SAMPLES) return 0;
  return s_ref[(uint32_t)i & (REF_SAMPLES - 1)];
}

bool ready() { return s_aec && s_delay.load() >= 0 && s_base.load() != INT32_MAX; }

// --- Замер задержки ----------------------------------------------------------------

uint32_t s_rng = 0x12345678;
int16_t noise(int amp) {
  s_rng ^= s_rng << 13;
  s_rng ^= s_rng >> 17;
  s_rng ^= s_rng << 5;
  return (int16_t)((int32_t)(s_rng % (2 * amp + 1)) - amp);
}

// Шум: bursts пачек по burstMs с паузами gapMs
int16_t *makeNoise(int bursts, int burstMs, int gapMs, size_t &len) {
  const size_t b = AUDIO_SAMPLE_RATE * burstMs / 1000, g = AUDIO_SAMPLE_RATE * gapMs / 1000;
  len = bursts * (b + g);
  auto *pcm = static_cast<int16_t *>(ps_malloc(len * sizeof(int16_t)));
  if (!pcm) return nullptr;
  size_t k = 0;
  for (int i = 0; i < bursts; i++) {
    for (size_t j = 0; j < b; j++) pcm[k++] = noise(AEC_CAL_LEVEL);
    for (size_t j = 0; j < g; j++) pcm[k++] = 0;
  }
  return pcm;
}

void waitQuiet(uint32_t extraMs) {
  const uint32_t t0 = millis();
  while (AudioOut::isBusy() && millis() - t0 < 10000) delay(20);
  delay(extraMs);
}

void fail(const char *msg) {
  strlcpy(s_error, msg, sizeof(s_error));
  s_state = (uint8_t)State::Failed;
  Console::printf("[AEC] замер не удался: %s\n", msg);
}

// Найти задержку: ref (что ушло в динамик) и mic (что услышал микрофон, с
// запасом MAX_DELAY) → сдвиг с наибольшей корреляцией. Сначала грубо (каждый
// 4-й отсчёт), потом точно вокруг найденного. Динамик маленький и окрашивает
// шум, поэтому сама корреляция невелика; уверенность — насколько пик выше
// лучшего значения вдали от него (1 − второй/пик), corr — нормированная.
void findDelay(const float *ref, size_t n, const float *mic, int32_t &best, float &quality, float &corrN) {
  auto corr = [&](int32_t lag, int step, double *er, double *em) {
    double c = 0, a = 0, b = 0;
    for (size_t i = 0; i < n; i += step) {
      const double r = ref[i], m = mic[i + lag];
      c += r * m;
      a += r * r;
      b += m * m;
    }
    if (er) *er = a;
    if (em) *em = b;
    return c;
  };
  constexpr int32_t STEP = 4, COARSE = MAX_DELAY / STEP;
  static float coarse[COARSE];
  double bestC = -1e300;
  best = 0;
  for (int32_t k = 0; k < COARSE; k++) {
    coarse[k] = (float)corr(k * STEP, STEP, nullptr, nullptr);
    if (coarse[k] > bestC) {
      bestC = coarse[k];
      best = k * STEP;
    }
  }
  // Второй пик — дальше 3 мс от главного
  const int32_t away = AUDIO_SAMPLE_RATE * 3 / 1000;
  double second = 0;
  for (int32_t k = 0; k < COARSE; k++)
    if (abs(k * STEP - best) > away && coarse[k] > second) second = coarse[k];
  quality = bestC > 0 ? (float)max(0.0, 1.0 - second / bestC) : 0;

  const int32_t from = max<int32_t>(0, best - 6), to = min<int32_t>(MAX_DELAY - 1, best + 6);
  bestC = -1e300;
  double er = 1, em = 1;
  for (int32_t lag = from; lag <= to; lag++) {
    double a, b;
    const double c = corr(lag, 1, &a, &b);
    if (c > bestC) {
      bestC = c;
      best = lag;
      er = a;
      em = b;
    }
  }
  corrN = bestC > 0 ? (float)(bestC / sqrt(er * em)) : 0;
}

void calTask(void *) {
  s_state = (uint8_t)State::Measuring;
  s_error[0] = 0;
  Console::printf("[AEC] замер задержки: колонка играет шум, в комнате нужна тишина\n");
  const bool wasOn = s_on.load();
  s_on = false;
  // Радио мешает замеру — на паузу (Assistant продолжит его после замера)
  Radio::pause();
  waitQuiet(600);

  size_t len = 0;
  int16_t *pcm = makeNoise(3, 250, 350, len);
  float *ref = static_cast<float *>(ps_malloc(len * sizeof(float)));
  float *mic = static_cast<float *>(ps_malloc((len + MAX_DELAY) * sizeof(float)));
  if (!pcm || !ref || !mic) {
    free(pcm);
    free(ref);
    free(mic);
    fail("нет памяти");
    s_on = wasOn;
    vTaskDelete(nullptr);
    return;
  }

  // Начало шума ищем по опорному сигналу: очередь звука могла быть не пуста
  const uint32_t r0 = s_refW.load();
  AudioOut::playBuffer(pcm, len);  // буфер теперь у AudioOut
  waitQuiet(AEC_MAX_DELAY_MS + 200);
  const uint32_t r1 = s_refW.load();

  int32_t start = -1;
  for (uint32_t i = r0; i != r1; i++) {
    const int16_t v = refAt((int32_t)i);
    if (abs(v) > AEC_CAL_LEVEL / 4) {
      start = (int32_t)i;
      break;
    }
  }
  bool ok = start >= 0 && (int32_t)(r1 - start) >= (int32_t)len;
  if (ok) {
    for (size_t i = 0; i < len; i++) ref[i] = refAt(start + (int32_t)i);
    const uint32_t micFrom = (uint32_t)(start + s_base.load());
    // int16 с микрофона — во вторую половину того же буфера, потом в float
    int16_t *raw16 = reinterpret_cast<int16_t *>(mic) + (len + MAX_DELAY);
    ok = AudioIn::readRaw(micFrom, raw16, len + MAX_DELAY);
    if (ok) for (size_t i = 0; i < len + MAX_DELAY; i++) mic[i] = raw16[i];
    else fail("звук микрофона уже вытеснен из буфера");
  } else {
    fail("шум не дошёл до динамика");
  }

  int32_t lag = 0;
  float q = 0, cn = 0;
  float echoRms = 0;
  if (ok) {
    double em = 0;
    for (size_t i = 0; i < len + MAX_DELAY; i++) em += (double)mic[i] * mic[i];
    echoRms = sqrtf((float)(em / (len + MAX_DELAY)));
    // Отбелить: разность соседних отсчётов (дважды) убирает гул и резонансы
    // динамика — пик корреляции становится узким
    for (int pass = 0; pass < 2; pass++) {
      for (size_t i = len - 1; i > 0; i--) ref[i] -= ref[i - 1];
      for (size_t i = len + MAX_DELAY - 1; i > 0; i--) mic[i] -= mic[i - 1];
      ref[0] = mic[0] = 0;
    }
    findDelay(ref, len, mic, lag, q, cn);
    Console::printf("[AEC] задержка %ld отсчётов (%.1f мс), уверенность %.2f, корреляция %.2f, эхо %.0f\n",
                    (long)lag, lag * 1000.0f / AUDIO_SAMPLE_RATE, q, cn, echoRms);
    if (q < AEC_MIN_QUALITY) {
      fail(echoRms < 50 ? "микрофон не слышит динамик (тихо?)" : "шум в микрофоне не похож на сыгранный (посторонний звук?)");
      ok = false;
    }
  }
  free(ref);
  free(mic);

  if (ok) {
    s_quality = q;
    s_delay = lag;
    s_prefs.putInt("delay", lag);
    s_prefs.putFloat("quality", q);
    // Насколько AEC ослабляет эхо: ещё шум, теперь с AEC; меряем вторую
    // половину, когда фильтр уже подстроился
    s_on = true;
    waitQuiet(200);
    size_t n2 = 0;
    int16_t *pcm2 = makeNoise(1, 1600, 0, n2);
    if (pcm2) {
      AudioOut::playBuffer(pcm2, n2);
      delay(AEC_MAX_DELAY_MS + 900);
      s_erleIn = s_erleOut = 0;
      s_erleOn = true;
      delay(600);
      s_erleOn = false;
      waitQuiet(100);
      s_erleDb = s_erleOut > 0 ? 10.0f * log10f((float)(s_erleIn / s_erleOut)) : 0;
      s_prefs.putFloat("erle", s_erleDb);
    }
    s_prefs.putBool("on", true);
    s_state = (uint8_t)State::Ok;
    Console::printf("[AEC] готово: задержка %.1f мс, эхо ослаблено на %.1f дБ — AEC включён\n",
                    lag * 1000.0f / AUDIO_SAMPLE_RATE, s_erleDb);
  } else {
    s_on = wasOn;
  }
  vTaskDelete(nullptr);
}

}  // namespace

void Aec::begin() {
  s_prefs.begin("aec", false);
  s_delay = s_prefs.getInt("delay", -1);
  s_quality = s_prefs.getFloat("quality", 0);
  s_erleDb = s_prefs.getFloat("erle", 0);
  s_ref = static_cast<int16_t *>(ps_calloc(REF_SAMPLES, sizeof(int16_t)));
  s_aec = aec_create(AUDIO_SAMPLE_RATE, AEC_FILTER_LENGTH, 1, AEC_MODE_SR_LOW_COST);
  if (s_aec) {
    s_chunk = aec_get_chunksize(s_aec);
    const size_t bytes = s_chunk * sizeof(int16_t);
    s_in = static_cast<int16_t *>(heap_caps_aligned_alloc(16, bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    s_rf = static_cast<int16_t *>(heap_caps_aligned_alloc(16, bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    s_out = static_cast<int16_t *>(heap_caps_aligned_alloc(16, bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    if (!s_in || !s_rf || !s_out || s_chunk > 1024) {
      aec_destroy(s_aec);
      s_aec = nullptr;
    }
  }
  if (!s_aec || !s_ref) {
    Console::printf("[AEC] не запустился (нет памяти) — микрофон без подавления эха\n");
    return;
  }
  s_on = s_delay.load() >= 0 && s_prefs.getBool("on", true);
  Console::printf("[AEC] кадр %d отсчётов; %s\n", s_chunk,
                  s_delay.load() < 0 ? "задержка не замерена (aec cal) — выключен"
                  : s_on ? "включён" : "выключен");
}

void Aec::pushRef(const int16_t *stereo, size_t frames) {
  if (!s_ref) return;
  uint32_t w = s_refW.load(std::memory_order_relaxed);
  const int32_t lag = (int32_t)(AudioIn::rawPosition() - w);
  int32_t base = s_base.load();
  if (lag < base) {
    s_base = base = lag;
  } else if (base != INT32_MAX && lag > base + AEC_GAP_SAMPLES) {
    // Динамик отстал: DMA играл нули — дописать их, чтобы не съехать
    const int32_t gap = min<int32_t>(lag - base, REF_SAMPLES);
    for (int32_t i = 0; i < gap; i++) s_ref[(w + i) & (REF_SAMPLES - 1)] = 0;
    w += gap;
    s_gaps++;
  }
  for (size_t i = 0; i < frames; i++) s_ref[(w + i) & (REF_SAMPLES - 1)] = stereo[2 * i];
  s_refW.store(w + frames, std::memory_order_release);
}

size_t Aec::process(const int16_t *raw, size_t n, uint32_t rawPos, int16_t *out) {
  const bool on = s_on.load() && ready();
  if (!on) {
    if (s_wasOn && s_fill) {  // выключили — дописать то, что ждало кадра
      memcpy(out, s_in, s_fill * sizeof(int16_t));
      memcpy(out + s_fill, raw, n * sizeof(int16_t));
      const size_t m = s_fill + n;
      s_fill = 0;
      s_wasOn = false;
      return m;
    }
    s_wasOn = false;
    memcpy(out, raw, n * sizeof(int16_t));
    return n;
  }
  s_wasOn = true;
  size_t produced = 0;
  for (size_t i = 0; i < n;) {
    if (!s_fill) s_inPos = rawPos + i;
    const size_t take = min<size_t>(n - i, s_chunk - s_fill);
    memcpy(s_in + s_fill, raw + i, take * sizeof(int16_t));
    s_fill += take;
    i += take;
    if (s_fill < s_chunk) break;
    const int32_t r0 = refIndexFor(s_inPos);
    for (int k = 0; k < s_chunk; k++) s_rf[k] = refAt(r0 + k);
    const uint32_t t0 = micros();
    aec_process(s_aec, s_in, s_rf, s_out);
    s_procUs = micros() - t0;
    if (s_erleOn.load()) {
      for (int k = 0; k < s_chunk; k++) {
        s_erleIn += (double)s_in[k] * s_in[k];
        s_erleOut += (double)s_out[k] * s_out[k];
      }
    }
    memcpy(out + produced, s_out, s_chunk * sizeof(int16_t));
    produced += s_chunk;
    s_fill = 0;
  }
  return produced;
}

bool Aec::enabled() { return s_on.load() && ready(); }

void Aec::setEnabled(bool on) {
  if (on && s_delay.load() < 0) {
    Console::printf("[AEC] сначала замерьте задержку: aec cal (или задайте: aec delay <мс>)\n");
    return;
  }
  s_on = on;
  s_prefs.putBool("on", on);
  Console::printf("[AEC] %s\n", on ? "включён" : "выключен");
}

int Aec::delayMs() {
  const int32_t d = s_delay.load();
  return d < 0 ? -1 : (int)lroundf(d * 1000.0f / AUDIO_SAMPLE_RATE);
}

void Aec::setDelayMs(int ms) {
  ms = constrain(ms, 0, AEC_MAX_DELAY_MS);
  s_delay = ms * AUDIO_SAMPLE_RATE / 1000;
  s_prefs.putInt("delay", s_delay.load());
  s_quality = 0;
  s_erleDb = 0;
  s_prefs.putFloat("quality", 0);
  s_prefs.putFloat("erle", 0);
  Console::printf("[AEC] задержка задана вручную: %d мс\n", ms);
}

bool Aec::calibrate() {
  if (!s_aec || calibrating()) return false;
  return xTaskCreatePinnedToCore(calTask, "aec-cal", 6144, nullptr, 2, nullptr, 1) == pdPASS;
}

bool Aec::calibrating() { return (State)s_state.load() == State::Measuring; }

void Aec::printStatus() {
  if (!s_aec) {
    Console::printf("[AEC] не запущен\n");
    return;
  }
  static const char *const kState[] = {"не замерялась", "идёт замер", "замерена", "замер не удался"};
  Console::printf("[AEC] %s; задержка %s (%s), уверенность %.2f, эхо ослаблено на %.1f дБ\n",
                  enabled() ? "включён" : "выключен",
                  delayMs() < 0 ? "—" : (String(delayMs()) + " мс").c_str(), kState[s_state.load()], s_quality,
                  s_erleDb);
  Console::printf("[AEC] кадр %d отсчётов, обработка %lu мкс (бюджет %d мкс), разрывов опоры %lu, база %ld\n",
                  s_chunk, (unsigned long)s_procUs.load(), s_chunk * 1000000 / AUDIO_SAMPLE_RATE,
                  (unsigned long)s_gaps.load(), (long)s_base.load());
  if (s_error[0]) Console::printf("[AEC] последняя ошибка: %s\n", s_error);
  Console::printf("[AEC] замер: aec cal; aec on|off; aec delay <мс>\n");
}

String Aec::statusJson() {
  static const char *const kState[] = {"idle", "measuring", "ok", "failed"};
  JsonDocument d;
  d["on"] = enabled();
  d["delay_ms"] = delayMs();
  d["quality"] = roundf(s_quality * 100) / 100;
  d["erle_db"] = roundf(s_erleDb * 10) / 10;
  d["state"] = kState[s_state.load()];
  d["error"] = s_error;
  d["available"] = s_aec != nullptr;
  String out;
  serializeJson(d, out);
  return out;
}
