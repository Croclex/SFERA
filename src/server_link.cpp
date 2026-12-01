#include "server_link.h"

#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <NetworkClientSecure.h>
#include <WiFi.h>

#include <atomic>
#include <memory>

#include "audio_in.h"
#include "audio_out.h"
#include "ca_certs.h"
#include "config.h"
#include "log.h"
#include "settings.h"

namespace {

using Backend::Kind;
using Backend::Result;

enum class Type : uint8_t { Listen, Text, Intent, Say, Health };

struct Request {
  Type type;
  uint32_t gen;
  char body[512];
};

constexpr size_t FRAME = AUDIO_SAMPLE_RATE / 50;  // 20 мс
constexpr uint32_t FRAME_MS = 20;

// Два адреса сервера: дома — напрямую по локальной сети (быстрее, работает
// без интернета), в поездке — через интернет (Tailscale Funnel, HTTPS).
// Запрос идёт на тот, что сработал последним; если подключиться не удалось —
// сразу на другой. После удачи через интернет домашний пробуем снова через
// SERVER_LOCAL_RETRY_MS.
enum Target : uint8_t { LOCAL = 0, REMOTE = 1 };
const char *const kTargetName[2] = {"дома", "через интернет"};

QueueHandle_t s_requests = nullptr;
QueueHandle_t s_results = nullptr;
SemaphoreHandle_t s_addrMutex = nullptr;
char s_base[2][112] = {"", ""};  // "http://192.168.100.79:8765", "https://….ts.net"
char s_key[72] = "";             // ключ доступа (X-Sfera-Key)
std::atomic<uint8_t> s_prefer{LOCAL};
uint32_t s_localRetryAt = 0;
std::atomic<uint32_t> s_gen{0};
std::atomic<bool> s_active{false};

bool stale(uint32_t gen) { return gen != s_gen.load(); }

// Снимок настроек для одного запроса (меняются из loop())
struct Endpoints {
  String base[2];
  String key;
};

Endpoints snapshot() {
  Endpoints e;
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  e.base[LOCAL] = s_base[LOCAL];
  e.base[REMOTE] = s_base[REMOTE];
  e.key = s_key;
  xSemaphoreGive(s_addrMutex);
  return e;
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
// Ровно n байт из ответа (или меньше, если соединение закрылось / 10 с тишины)
size_t readExact(NetworkClient *s, uint8_t *dst, size_t n) {
  size_t got = 0;
  uint32_t last = millis();
  while (got < n && millis() - last < 10000) {
    const int a = s->available();
    if (a > 0) {
      got += s->readBytes(dst + got, min((size_t)a, n - got));
      last = millis();
    } else if (!s->connected()) {
      break;
    } else {
      vTaskDelay(pdMS_TO_TICKS(2));
    }
  }
  return got;
}

// Одно соединение на запрос: JSON ответа и голос ответа идут по нему же
// (keep-alive), чтобы не делать второе TLS-рукопожатие (~1 с на ESP32).
struct Session {
  NetworkClient plain;
  NetworkClientSecure secure;
  HTTPClient http;
  Endpoints ep;
  int target = -1;  // по какому адресу соединились
  uint32_t inlineMs = 0;  // чтение голоса, пришедшего в том же ответе

  Session() {
    secure.setCACert(kServerRootCA);
    secure.setHandshakeTimeout(15);
    http.setReuse(true);
    static const char *kHeaders[] = {"X-Sfera-Json-Length"};
    http.collectHeaders(kHeaders, 1);
  }

  bool begin(const String &url) {
    const bool tls = url.startsWith("https://");
    NetworkClient &c = tls ? static_cast<NetworkClient &>(secure) : plain;
    // Сервер закрыл соединение — сбросить TLS-контекст: иначе повторное
    // подключение того же NetworkClientSecure виснет до таймаута чтения
    if (!c.connected()) c.stop();
    if (!http.begin(c, url)) return false;
    // Дома сервер рядом: долго ждать подключения незачем, лучше сразу
    // попробовать адрес через интернет
    http.setConnectTimeout(tls ? 8000 : 1500);
    if (ep.key.length()) http.addHeader("X-Sfera-Key", ep.key);
    return true;
  }

  void close() {
    http.end();
    plain.stop();
    secure.stop();
  }
};

// Ответ с голосом внутри (X-Sfera-Inline): строка JSON, \n, PCM
bool readInline(Session &ss, String &resp, Result &r) {
  const int jsonLen = ss.http.header("X-Sfera-Json-Length").toInt();
  const int total = ss.http.getSize();
  const int pcmLen = total - jsonLen;
  if (jsonLen <= 0 || jsonLen > 8192 || pcmLen < 0 || pcmLen > SERVER_MAX_REPLY_S * AUDIO_SAMPLE_RATE * 2) {
    snprintf(r.error, sizeof(r.error), "ответ сервера: JSON %d из %d байт", jsonLen, total);
    return false;
  }
  NetworkClient *s = ss.http.getStreamPtr();
  std::unique_ptr<char[]> head(new char[jsonLen + 1]);
  if (readExact(s, reinterpret_cast<uint8_t *>(head.get()), jsonLen) != (size_t)jsonLen) {
    fail(r, "ответ сервера оборвался");
    return false;
  }
  head[jsonLen] = 0;
  resp = head.get();
  if (pcmLen < 2) return true;
  const uint32_t t0 = millis();
  auto *pcm = static_cast<uint8_t *>(ps_malloc(pcmLen));
  if (!pcm) {
    fail(r, "нет памяти под голос ответа");
    return false;
  }
  const size_t got = readExact(s, pcm, pcmLen);
  if (got < 2) {
    free(pcm);
    fail(r, "голос ответа не загрузился");
    return false;
  }
  r.pcm = reinterpret_cast<int16_t *>(pcm);
  r.samples = got / 2;
  ss.inlineMs = millis() - t0;
  return true;
}

void markWorked(int target) {
  s_prefer = target;
  if (target == REMOTE) s_localRetryAt = millis() + SERVER_LOCAL_RETRY_MS;
}

// Порядок адресов для нового запроса
void order(const Endpoints &ep, int out[2], int &n) {
  n = 0;
  int first = s_prefer;
  if (first == REMOTE && (int32_t)(millis() - s_localRetryAt) >= 0) first = LOCAL;  // пора снова попробовать дом
  for (int t : {first, 1 - first}) {
    if (ep.base[t].length()) out[n++] = t;
  }
}

bool post(Session &ss, const char *path, const char *ctype, const uint8_t *data, size_t len, String &resp,
          Result &r) {
  int targets[2], n;
  order(ss.ep, targets, n);
  if (!n) {
    fail(r, "сервер не задан");
    return false;
  }
  for (int i = 0; i < n; i++) {
    const int t = targets[i];
    if (!ss.begin(ss.ep.base[t] + path)) {
      fail(r, "неверный адрес сервера");
      continue;
    }
    ss.http.setTimeout(SERVER_TIMEOUT_MS);
    ss.http.addHeader("Content-Type", ctype);
    // Голос — в том же ответе: без второго запроса (через интернет это
    // лишнее TLS-рукопожатие, ~2,5 с). Старый сервер заголовок не знает и
    // отвечает как раньше — тогда голос скачивается отдельно.
    ss.http.addHeader("X-Sfera-Inline", "1");
    const int code = ss.http.POST(const_cast<uint8_t *>(data), len);
    if (code == 200) {
      ss.target = t;
      markWorked(t);
      if (ss.http.hasHeader("X-Sfera-Json-Length")) return readInline(ss, resp, r);
      resp = ss.http.getString();
      return true;
    }
    if (code < 0) snprintf(r.error, sizeof(r.error), "%s: %s", kTargetName[t], HTTPClient::errorToString(code).c_str());
    else if (code == 401) snprintf(r.error, sizeof(r.error), "%s: неверный ключ (server key)", kTargetName[t]);
    else snprintf(r.error, sizeof(r.error), "%s: сервер ответил HTTP %d", kTargetName[t], code);
    ss.close();
    // На другой адрес — только если до этого не подключились вовсе: иначе
    // сервер фразу уже получил
    if (code != HTTPC_ERROR_CONNECTION_REFUSED) return false;
    if (i + 1 < n) Console::printf("[SRV] %s — нет связи, пробую %s\n", kTargetName[t], kTargetName[targets[i + 1]]);
  }
  return false;
}

bool download(Session &ss, const char *path, Result &r) {
  if (ss.target < 0) return false;
  // По HTTPS — новое соединение: повторный запрос по тому же
  // NetworkClientSecure через Funnel не получает ответа (таймаут чтения),
  // хотя сервер соединение держит. Дома (HTTP) соединение переиспользуется.
  if (ss.ep.base[ss.target].startsWith("https://")) ss.close();
  if (!ss.begin(ss.ep.base[ss.target] + path)) return false;
  ss.http.setTimeout(10000);
  const int code = ss.http.GET();
  const int len = ss.http.getSize();
  if (code != 200 || len <= 0 || len > SERVER_MAX_REPLY_S * AUDIO_SAMPLE_RATE * 2) {
    snprintf(r.error, sizeof(r.error), "голос ответа: HTTP %d, %d байт", code, len);
    return false;
  }
  auto *pcm = static_cast<uint8_t *>(ps_malloc(len));
  if (!pcm) {
    fail(r, "нет памяти под голос ответа");
    return false;
  }
  NetworkClient *s = ss.http.getStreamPtr();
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
  if (got < 2) {
    free(pcm);
    fail(r, "голос ответа не загрузился");
    return false;
  }
  r.pcm = reinterpret_cast<int16_t *>(pcm);
  r.samples = got / 2;
  return true;
}

// `server`: оба адреса и /v1/health каждого
void health(Session &ss) {
  bool any = false;
  for (int t : {LOCAL, REMOTE}) {
    if (!ss.ep.base[t].length()) continue;
    any = true;
    const uint32_t t0 = millis();
    if (!ss.begin(ss.ep.base[t] + "/v1/health")) {
      Console::printf("[SRV] %s %s: неверный адрес\n", kTargetName[t], ss.ep.base[t].c_str());
      continue;
    }
    ss.http.setTimeout(8000);
    const int code = ss.http.GET();
    if (code == 200) {
      String body = ss.http.getString();
      body.trim();
      Console::printf("[SRV] %s %s (%lu мс): %s\n", kTargetName[t], ss.ep.base[t].c_str(),
                      (unsigned long)(millis() - t0), body.c_str());
      if (ss.ep.key.length() && body.indexOf("\"city\"") < 0) Console::printf("[SRV]   ключ не подошёл\n");
    } else {
      Console::printf("[SRV] %s %s не отвечает: %s\n", kTargetName[t], ss.ep.base[t].c_str(),
                      code < 0 ? HTTPClient::errorToString(code).c_str() : String(code).c_str());
    }
    ss.close();
  }
  if (!any) Console::printf("[SRV] сервер не задан: server <IP MiniPC> и/или server remote https://…\n");
  Console::printf("[SRV] ключ доступа: %s; сейчас запросы идут %s\n", ss.ep.key.length() ? "задан" : "не задан",
                  kTargetName[s_prefer.load()]);
}

// Замеры одного запроса для лога: где уходит время ответа
struct Timing {
  uint32_t upBytes = 0, downBytes = 0;
  uint32_t postMs = 0;      // отправка + обработка на сервере + JSON ответа
  uint32_t downloadMs = 0;  // загрузка голоса ответа
  int stt = -1, rules = -1, llm = -1, reply = -1, tts = -1;  // timing_ms сервера
};

bool parse(Session &ss, const String &body, Result &r, Timing &tm) {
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
  strlcpy(r.tz, doc["tz"] | "", sizeof(r.tz));
  JsonObject t = doc["timing_ms"];
  tm.stt = t["stt"] | -1;
  tm.rules = t["rules"] | -1;
  tm.llm = t["llm"] | -1;
  tm.reply = t["reply"] | -1;
  tm.tts = t["tts"] | -1;
  if (r.pcm) {  // голос пришёл в том же ответе
    tm.downloadMs = ss.inlineMs;
    tm.downBytes = r.samples * 2;
    return true;
  }
  const char *audio = doc["audio"] | "";
  if (!*audio) return true;
  const uint32_t t0 = millis();
  if (!download(ss, audio, r)) return false;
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
    Console::printf("[SRV]   голос ответа %lu КБ: %lu мс (%.0f КБ/с)\n", (unsigned long)(tm.downBytes + 1023) / 1024,
                    (unsigned long)tm.downloadMs, tm.downloadMs ? tm.downBytes / 1.024f / tm.downloadMs : 0.0f);
  }
}

void process(const Request &q) {
  // Соединение (с TLS-контекстом в несколько КБ) — не на стеке задачи
  static Session *ssp = new Session();
  Session &ss = *ssp;
  ss.ep = snapshot();
  ss.target = -1;
  ss.inlineMs = 0;
  if (q.type == Type::Health) {
    health(ss);
    return;
  }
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
        ok = post(ss, "/v1/utterance", "application/octet-stream", reinterpret_cast<uint8_t *>(buf + from),
                  n * sizeof(int16_t), resp, r);
      }
      free(buf);
      break;
    }
    case Type::Health:
      break;
    case Type::Text:
    case Type::Intent:
    case Type::Say: {
      const char *path = q.type == Type::Text ? "/v1/text" : q.type == Type::Intent ? "/v1/intent" : "/v1/say";
      tm.upBytes = strlen(q.body);
      ok = post(ss, path, "application/json", reinterpret_cast<const uint8_t *>(q.body), strlen(q.body), resp, r);
      break;
    }
  }
  tm.postMs = millis() - t0 - ss.inlineMs;  // чтение голоса — отдельной строкой
  if (ok) ok = parse(ss, resp, r, tm);
  if (!ok) {  // голос мог уже прийти в ответе
    free(r.pcm);
    r.pcm = nullptr;
    r.samples = 0;
  }
  ss.close();
  if (stale(q.gen)) {  // отменили, пока шёл запрос
    free(r.pcm);
    return;
  }
  r.ok = ok;
  if (ok) {
    Console::printf("[SRV] %s: «%s» → %s «%s»\n", kTargetName[ss.target < 0 ? 0 : ss.target], r.text, r.intent,
                    r.reply);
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
  // Новый запрос отменяет предыдущий; проверка связи (`server`) — нет
  q.gen = type == Type::Health ? s_gen.load() : ++s_gen;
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

namespace {
// «192.168.100.79» → «http://192.168.100.79:8765»; адрес со схемой — как есть
String normalize(String a, bool remote) {
  a.trim();
  while (a.endsWith("/")) a.remove(a.length() - 1);
  if (a.isEmpty()) return a;
  if (!a.startsWith("http://") && !a.startsWith("https://")) {
    a = (remote ? "https://" : "http://") + a;
    // порт по умолчанию — только для домашнего адреса без порта
    if (!remote && a.indexOf(':', 7) < 0) a += ":" + String(SERVER_DEFAULT_PORT);
  }
  return a;
}

void store(int target, const String &value) {
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  strlcpy(s_base[target], value.c_str(), sizeof(s_base[target]));
  xSemaphoreGive(s_addrMutex);
}
}  // namespace

void Backend::begin() {
  s_requests = xQueueCreate(2, sizeof(Request));
  s_results = xQueueCreate(2, sizeof(Result));
  s_addrMutex = xSemaphoreCreateMutex();
  store(LOCAL, normalize(Settings::server(), false));
  store(REMOTE, normalize(Settings::serverRemote(), true));
  strlcpy(s_key, Settings::serverKey().c_str(), sizeof(s_key));
  // 16 КБ: TLS-рукопожатие (mbedTLS) идёт на стеке этой задачи
  xTaskCreatePinnedToCore(serverTask, "server", 16384, nullptr, 2, nullptr, 1);
}

bool Backend::ready() { return (s_base[LOCAL][0] || s_base[REMOTE][0]) && WiFi.status() == WL_CONNECTED; }

String Backend::address() {
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  String a = s_base[LOCAL];
  xSemaphoreGive(s_addrMutex);
  return a;
}

String Backend::remote() {
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  String a = s_base[REMOTE];
  xSemaphoreGive(s_addrMutex);
  return a;
}

bool Backend::hasKey() { return s_key[0]; }

void Backend::setAddress(const String &hostPort) {
  const String a = normalize(hostPort, false);
  Settings::setServer(a);
  store(LOCAL, a);
  s_prefer = LOCAL;
}

void Backend::setRemote(const String &url) {
  const String a = normalize(url, true);
  Settings::setServerRemote(a);
  store(REMOTE, a);
  if (a.isEmpty()) s_prefer = LOCAL;
}

void Backend::setKey(const String &key) {
  String k = key;
  k.trim();
  Settings::setServerKey(k);
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  strlcpy(s_key, k.c_str(), sizeof(s_key));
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
  if (WiFi.status() != WL_CONNECTED) {
    Console::printf("[SRV] нет Wi-Fi\n");
    return;
  }
  if (!submit(Type::Health, nullptr)) Console::printf("[SRV] сервер не задан: server <IP MiniPC> и/или server remote https://…\n");
}
