#include "server_link.h"

#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <WiFi.h>

#include <atomic>

#include "audio_in.h"
#include "audio_out.h"
#include "config.h"
#include "log.h"
#include "settings.h"

namespace {

using Backend::Kind;
using Backend::Result;

enum class Type : uint8_t { Listen, Text, Intent, Say };

struct Request {
  Type type;
  uint32_t gen;
  char body[512];
};

constexpr size_t FRAME = AUDIO_SAMPLE_RATE / 50;  // 20 мс
constexpr uint32_t FRAME_MS = 20;

QueueHandle_t s_requests = nullptr;
QueueHandle_t s_results = nullptr;
SemaphoreHandle_t s_addrMutex = nullptr;
char s_addr[64] = "";
std::atomic<uint32_t> s_gen{0};
std::atomic<bool> s_active{false};

bool stale(uint32_t gen) { return gen != s_gen.load(); }

String url(const char *path) {
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  String u = String("http://") + s_addr + path;
  xSemaphoreGive(s_addrMutex);
  return u;
}

void fail(Result &r, const char *fmt, const char *arg = "") { snprintf(r.error, sizeof(r.error), fmt, arg); }

// --- Запись фразы --------------------------------------------------------------
// Детектор речи по энергии кадров 20 мс: шум комнаты оценивается по первым
// 100 мс и дальше по тихим кадрам; речь — 3 громких кадра подряд; конец —
// UTT_END_SILENCE_MS тишины. Фраза отдаётся с UTT_PREROLL_MS до начала речи.
bool capture(uint32_t gen, Result &r, int16_t *&buf, size_t &from, size_t &count) {
  // Не записывать собственный сигнал или ответ колонки
  const uint32_t waitStart = millis();
  while (AudioOut::isBusy() && millis() - waitStart < SERVER_MAX_REPLY_S * 1000) {
    if (stale(gen)) return false;
    vTaskDelay(pdMS_TO_TICKS(10));
  }

  const size_t maxFrames = (LISTEN_WINDOW_MS + UTT_MAX_MS) / FRAME_MS;
  buf = static_cast<int16_t *>(ps_malloc(maxFrames * FRAME * sizeof(int16_t)));
  if (!buf) {
    fail(r, "нет памяти под запись");
    return false;
  }

  uint32_t cursor = AudioIn::position();
  // Отметка для лога: до неё колонка ждала, пока доиграет её собственный звук
  Console::printf("[SRV] слушаю фразу…\n");
  float noise = 0, peak = 0, thr = VAD_MIN_RMS;
  int loudRun = 0, start = -1, speech = 0, quiet = 0;
  size_t i = 0;
  for (; i < maxFrames; i++) {
    if (stale(gen)) return false;
    int16_t *f = buf + i * FRAME;
    if (!AudioIn::read(cursor, f, FRAME, 500)) {
      fail(r, "микрофон не отвечает");
      return false;
    }
    float acc = 0;
    for (size_t k = 0; k < FRAME; k++) acc += (float)f[k] * f[k];
    const float rms = sqrtf(acc / FRAME);

    if (i < 5) {  // калибровка по первым 100 мс
      noise += rms / 5;
      if (i == 4) noise = constrain(noise, 30.0f, 150.0f);
      continue;
    }
    thr = max(noise * VAD_FACTOR, (float)VAD_MIN_RMS);
    const bool loud = rms >= thr;

    if (start < 0) {
      if (loud) {
        if (++loudRun >= 3) {
          start = (int)i - 2;
          speech = 3;
          quiet = 0;
          peak = rms;
        }
      } else {
        loudRun = 0;
        noise = noise * 0.95f + rms * 0.05f;
      }
      if (start < 0 && i * FRAME_MS >= LISTEN_WINDOW_MS) {
        r.silence = true;
        return false;
      }
      continue;
    }

    peak = max(peak, rms);
    if (loud) {
      speech++;
      quiet = 0;
    } else {
      quiet++;
    }
    if (quiet * FRAME_MS >= UTT_END_SILENCE_MS) {
      if (speech * FRAME_MS >= UTT_MIN_SPEECH_MS) break;
      start = -1;  // короткий стук, а не речь — ждём дальше
      loudRun = 0;
    }
    if (start >= 0 && (i - start) * FRAME_MS >= UTT_MAX_MS) break;
  }
  if (start < 0) {
    r.silence = true;
    return false;
  }

  const int pre = UTT_PREROLL_MS / FRAME_MS;
  const size_t first = start > pre ? start - pre : 0;
  const size_t last = min(i, i - quiet + 10);  // 200 мс тишины после речи
  from = first * FRAME;
  count = (last - first) * FRAME;
  Console::printf("[SRV] фраза %.1f с (шум %.0f, порог %.0f, пик %.0f) → сервер\n",
                  (float)count / AUDIO_SAMPLE_RATE, noise, thr, peak);
  return true;
}

// --- HTTP ----------------------------------------------------------------------
bool post(const char *path, const char *ctype, const uint8_t *data, size_t len, String &resp, Result &r) {
  HTTPClient http;
  NetworkClient client;
  if (!http.begin(client, url(path))) {
    fail(r, "неверный адрес сервера");
    return false;
  }
  http.setConnectTimeout(3000);
  http.setTimeout(SERVER_TIMEOUT_MS);
  http.addHeader("Content-Type", ctype);
  const int code = http.POST(const_cast<uint8_t *>(data), len);
  if (code != 200) {
    if (code < 0) fail(r, "сеть: %s", HTTPClient::errorToString(code).c_str());
    else snprintf(r.error, sizeof(r.error), "сервер ответил HTTP %d", code);
    http.end();
    return false;
  }
  resp = http.getString();
  http.end();
  return true;
}

bool download(const char *path, Result &r) {
  HTTPClient http;
  NetworkClient client;
  if (!http.begin(client, url(path))) return false;
  http.setConnectTimeout(3000);
  http.setTimeout(10000);
  const int code = http.GET();
  const int len = http.getSize();
  if (code != 200 || len <= 0 || len > SERVER_MAX_REPLY_S * AUDIO_SAMPLE_RATE * 2) {
    snprintf(r.error, sizeof(r.error), "голос ответа: HTTP %d, %d байт", code, len);
    http.end();
    return false;
  }
  auto *pcm = static_cast<uint8_t *>(ps_malloc(len));
  if (!pcm) {
    fail(r, "нет памяти под голос ответа");
    http.end();
    return false;
  }
  NetworkClient *s = http.getStreamPtr();
  size_t got = 0;
  uint32_t last = millis();
  while (got < (size_t)len && millis() - last < 10000) {
    const int a = s->available();
    if (a > 0) {
      got += s->readBytes(pcm + got, min((size_t)a, (size_t)len - got));
      last = millis();
    } else if (!s->connected()) {
      break;
    } else {
      vTaskDelay(pdMS_TO_TICKS(2));
    }
  }
  http.end();
  if (got < 2) {
    free(pcm);
    fail(r, "голос ответа не загрузился");
    return false;
  }
  r.pcm = reinterpret_cast<int16_t *>(pcm);
  r.samples = got / 2;
  return true;
}

// Замеры одного запроса для лога: где уходит время ответа
struct Timing {
  uint32_t upBytes = 0, downBytes = 0;
  uint32_t postMs = 0;      // отправка + обработка на сервере + JSON ответа
  uint32_t downloadMs = 0;  // загрузка голоса ответа
  int stt = -1, rules = -1, llm = -1, reply = -1, tts = -1;  // timing_ms сервера
};

bool parse(const String &body, Result &r, Timing &tm) {
  JsonDocument doc;
  if (deserializeJson(doc, body)) {
    fail(r, "сервер прислал не JSON");
    return false;
  }
  strlcpy(r.text, doc["text"] | "", sizeof(r.text));
  strlcpy(r.reply, doc["reply"] | "", sizeof(r.reply));
  strlcpy(r.intent, doc["intent"] | "none", sizeof(r.intent));
  JsonObject s = doc["slots"];
  r.hasTime = s["hour"].is<int>();
  r.all = s["all"] | false;
  r.hour = s["hour"] | 0;
  r.minute = s["minute"] | 0;
  strlcpy(r.day, s["day"] | "", sizeof(r.day));
  r.seconds = s["seconds"] | 0;
  r.level = s["level"] | 0;
  strlcpy(r.note, s["text"] | "", sizeof(r.note));
  JsonObject t = doc["timing_ms"];
  tm.stt = t["stt"] | -1;
  tm.rules = t["rules"] | -1;
  tm.llm = t["llm"] | -1;
  tm.reply = t["reply"] | -1;
  tm.tts = t["tts"] | -1;
  const char *audio = doc["audio"] | "";
  if (!*audio) return true;
  const uint32_t t0 = millis();
  if (!download(audio, r)) return false;
  tm.downloadMs = millis() - t0;
  tm.downBytes = r.samples * 2;
  return true;
}

// «ответ 1840 мс после фразы: отправка 52 КБ + сервер 1210 мс (распознавание 740,
// LLM —, голос 95, прочее 12) + сеть ~180 мс, загрузка голоса 77 КБ 410 мс»
void printTiming(const Timing &tm) {
  int server = 0;
  for (int v : {tm.stt, tm.rules, tm.llm, tm.reply, tm.tts}) server += v > 0 ? v : 0;
  const int net = max(0, (int)tm.postMs - server);
  auto part = [](int v) { return v < 0 ? String("—") : String(v); };
  Console::printf("[SRV] ответ через %lu мс после фразы:\n", (unsigned long)(tm.postMs + tm.downloadMs));
  Console::printf("[SRV]   запрос %lu мс: отправка %lu КБ и сеть ~%d мс, сервер %d мс "
                  "(распознавание %s, правила %s, LLM %s, текст %s, голос %s)\n",
                  (unsigned long)tm.postMs, (unsigned long)(tm.upBytes + 1023) / 1024, net, server,
                  part(tm.stt).c_str(), part(tm.rules).c_str(), part(tm.llm).c_str(), part(tm.reply).c_str(),
                  part(tm.tts).c_str());
  if (tm.downBytes) {
    Console::printf("[SRV]   загрузка голоса %lu КБ: %lu мс (%.0f КБ/с)\n", (unsigned long)(tm.downBytes + 1023) / 1024,
                    (unsigned long)tm.downloadMs, tm.downloadMs ? tm.downBytes / 1.024f / tm.downloadMs : 0.0f);
  }
}

void process(const Request &q) {
  Result r{};
  r.gen = q.gen;
  r.kind = (q.type == Type::Listen || q.type == Type::Text) ? Kind::Phrase : Kind::Reply;
  String resp;
  bool ok = false;
  Timing tm;
  uint32_t t0 = millis();

  switch (q.type) {
    case Type::Listen: {
      int16_t *buf = nullptr;
      size_t from = 0, n = 0;
      if (capture(q.gen, r, buf, from, n)) {
        t0 = millis();  // время ответа считаем от конца фразы, а не от начала записи
        tm.upBytes = n * sizeof(int16_t);
        ok = post("/v1/utterance", "application/octet-stream", reinterpret_cast<uint8_t *>(buf + from),
                  n * sizeof(int16_t), resp, r);
      }
      free(buf);
      break;
    }
    case Type::Text:
    case Type::Intent:
    case Type::Say: {
      const char *path = q.type == Type::Text ? "/v1/text" : q.type == Type::Intent ? "/v1/intent" : "/v1/say";
      tm.upBytes = strlen(q.body);
      ok = post(path, "application/json", reinterpret_cast<const uint8_t *>(q.body), strlen(q.body), resp, r);
      break;
    }
  }
  tm.postMs = millis() - t0;
  if (ok) ok = parse(resp, r, tm);
  if (stale(q.gen)) {  // отменили, пока шёл запрос
    free(r.pcm);
    return;
  }
  r.ok = ok;
  if (ok) {
    Console::printf("[SRV] «%s» → %s «%s»\n", r.text, r.intent, r.reply);
    printTiming(tm);
  }
  if (xQueueSend(s_results, &r, pdMS_TO_TICKS(1000)) != pdTRUE) free(r.pcm);
}

void serverTask(void *) {
  static Request q;  // большая структура — не на стеке задачи
  for (;;) {
    if (xQueueReceive(s_requests, &q, portMAX_DELAY) != pdTRUE) continue;
    if (stale(q.gen)) continue;
    s_active = true;
    process(q);
    s_active = false;
  }
}

bool submit(Type type, const char *body) {
  if (!Backend::ready()) return false;
  static Request q;  // вызывается только из loop()
  q.type = type;
  q.gen = ++s_gen;  // новый запрос отменяет предыдущий
  strlcpy(q.body, body ? body : "", sizeof(q.body));
  return xQueueSend(s_requests, &q, 0) == pdTRUE;
}

String jsonText(const char *key, const char *value) {
  JsonDocument doc;
  doc[key] = value;
  String out;
  serializeJson(doc, out);
  return out;
}

}  // namespace

void Backend::begin() {
  s_requests = xQueueCreate(2, sizeof(Request));
  s_results = xQueueCreate(2, sizeof(Result));
  s_addrMutex = xSemaphoreCreateMutex();
  strlcpy(s_addr, Settings::server().c_str(), sizeof(s_addr));
  xTaskCreatePinnedToCore(serverTask, "server", 8192, nullptr, 2, nullptr, 1);
}

bool Backend::ready() { return s_addr[0] && WiFi.status() == WL_CONNECTED; }

String Backend::address() {
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  String a = s_addr;
  xSemaphoreGive(s_addrMutex);
  return a;
}

void Backend::setAddress(const String &hostPort) {
  String a = hostPort;
  a.trim();
  if (a.startsWith("http://")) a.remove(0, 7);
  while (a.endsWith("/")) a.remove(a.length() - 1);
  if (!a.isEmpty() && a.indexOf(':') < 0) a += ":" + String(SERVER_DEFAULT_PORT);
  Settings::setServer(a);
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  strlcpy(s_addr, a.c_str(), sizeof(s_addr));
  xSemaphoreGive(s_addrMutex);
}

bool Backend::listen() { return submit(Type::Listen, nullptr); }
bool Backend::askText(const char *text) { return submit(Type::Text, jsonText("text", text).c_str()); }
bool Backend::intent(const char *json) { return submit(Type::Intent, json); }
bool Backend::say(const char *text) { return submit(Type::Say, jsonText("text", text).c_str()); }

void Backend::cancel() { s_gen++; }
bool Backend::busy() { return s_active.load() || uxQueueMessagesWaiting(s_requests) > 0; }
uint32_t Backend::generation() { return s_gen.load(); }

bool Backend::poll(Result &out) { return s_results && xQueueReceive(s_results, &out, 0) == pdTRUE; }

void Backend::printStatus() {
  const String a = address();
  if (a.isEmpty()) {
    Console::printf("[SRV] сервер не задан: server <IP MiniPC>[:порт]\n");
    return;
  }
  if (WiFi.status() != WL_CONNECTED) {
    Console::printf("[SRV] %s — нет Wi-Fi\n", a.c_str());
    return;
  }
  HTTPClient http;
  NetworkClient client;
  http.begin(client, "http://" + a + "/v1/health");
  http.setConnectTimeout(3000);
  http.setTimeout(3000);
  const int code = http.GET();
  if (code == 200) Console::printf("[SRV] %s: %s\n", a.c_str(), http.getString().c_str());
  else Console::printf("[SRV] %s не отвечает: %s\n", a.c_str(),
                       code < 0 ? HTTPClient::errorToString(code).c_str() : String(code).c_str());
  http.end();
}
