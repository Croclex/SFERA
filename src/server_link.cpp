#include "server_link.h"

#include <ArduinoJson.h>
#include <LittleFS.h>
#include <HTTPClient.h>
#include <NetworkClientSecure.h>
#include <WiFi.h>

#include <atomic>
#include <memory>

#include "aec.h"
#include "audio_in.h"
#include "audio_out.h"
#include "ca_certs.h"
#include "config.h"
#include "log.h"
#include "mulaw.h"
#include "settings.h"
#include "version.h"

namespace {

using Backend::Kind;
using Backend::Result;

enum class Type : uint8_t { Listen, Text, Intent, Say, Health, EndDialog, Release };

struct Request {
  Type type;
  uint32_t gen;
  char body[Backend::MAX_BODY + 1];
};

constexpr size_t FRAME = AUDIO_SAMPLE_RATE / 50;  // 20 мс
constexpr uint32_t FRAME_MS = 20;
// Тишины после речи во фразу входит 200 мс: остальное от UTT_END_SILENCE_MS
// отрезается, и столько кадров с конца записи на сервер ещё не шлются
constexpr int UTT_TAIL_FRAMES = 10;
constexpr int UTT_HOLD_FRAMES = UTT_END_SILENCE_MS / FRAME_MS - UTT_TAIL_FRAMES;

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
std::atomic<uint32_t> s_localRetryAt{0};
std::atomic<uint8_t> s_localRetries{0};  // сколько раз подряд дома не ответили
std::atomic<uint32_t> s_gen{0};
std::atomic<bool> s_active{false};

// Запись фразы — для Assistant: решить, кто отвечает, плата или сервер
std::atomic<uint32_t> s_capGen{0};
std::atomic<uint8_t> s_capState{(uint8_t)Backend::PhraseState::None};
std::atomic<uint32_t> s_capDurMs{0};
std::atomic<uint32_t> s_capEndMs{0};
std::atomic<uint32_t> s_capFrom{0};
std::atomic<uint32_t> s_capTo{0};
std::atomic<uint32_t> s_shortFrom{0};
std::atomic<uint32_t> s_shortTo{0};
std::atomic<bool> s_hasShort{false};
// Решение Assistant по записанной фразе: сначала код, потом номер запроса
std::atomic<uint8_t> s_decSend{0};
std::atomic<uint32_t> s_decGen{0};

void setCapture(Backend::PhraseState st) { s_capState = (uint8_t)st; }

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

// Отправка фразы во время записи (этап 12, ниже): capture() сообщает, с какого
// отсчёта начинается фраза, докуда её уже можно слать и что начало было ложным
void upStart(const int16_t *buf, size_t from);
void upReady(size_t upto);
void upEnd(size_t upto);  // фраза закончилась: дослать до upto и метку конца
void upAbort();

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

  // Отвечают часто сразу, пока ещё ждём, чтобы стихло эхо (TAIL_MS): начало
  // слова уже прозвучало. Берём звук чуть раньше — в запись он войдёт, а на
  // детектор речи не влияет. Без подавления эха там хвост собственного голоса
  const int back = Aec::enabled() ? UTT_LOOKBACK_MS / (int)FRAME_MS : 0;
  uint32_t cursor = AudioIn::position() - back * FRAME;
  const uint32_t base = cursor;  // позиция AudioIn кадра 0
  s_hasShort = false;
  s_capGen = gen;
  setCapture(Backend::PhraseState::Waiting);
  // Отметка для лога: до неё колонка ждала, пока доиграет её собственный звук
  Console::printf("[SRV] слушаю фразу…\n");
  float noise = 0, peak = 0, thr = VAD_MIN_RMS;
  int loudRun = 0, start = -1, speech = 0, quiet = 0;
  size_t i = 0;
  // Первый кадр фразы: UTT_PREROLL_MS до речи, а если говорили уже в начале
  // записи — всё, что есть
  const auto firstFrame = [back](int start) {
    const int pre = UTT_PREROLL_MS / (int)FRAME_MS;
    return (size_t)(start > pre && start > back + 10 ? start - pre : 0);
  };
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

    if ((int)i < back) continue;
    if ((int)i < back + 5) {  // калибровка по первым 100 мс
      noise += rms / 5;
      if ((int)i == back + 4) noise = constrain(noise, 30.0f, (float)VAD_NOISE_MAX);
      continue;
    }
    thr = max(noise * VAD_FACTOR, (float)VAD_MIN_RMS);
    const bool loud = rms >= thr;

    if (start < 0) {
      if (loud) {
        if (++loudRun >= 3) {
          start = (int)i - 2;
          setCapture(Backend::PhraseState::Speaking);
          upStart(buf, firstFrame(start) * FRAME);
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
    // Конец речи: тише порога или намного тише пика речи. Второе — для шумной
    // комнаты: фон у порога то и дело перескакивает его, и 0,8 с тишины подряд
    // не набиралось — фраза писалась до UTT_MAX_MS
    const bool speaking = loud && rms >= peak * VAD_END_REL;
    if (speaking) {
      speech++;
      quiet = 0;
    } else {
      quiet++;
    }
    // Слать можно всё, что старше UTT_HOLD_FRAMES: в конце фразы обрезается
    // ровно столько тишины, так что ушедшее на сервер в фразу точно войдёт
    if ((int)i - UTT_HOLD_FRAMES >= start) upReady(((int)i - UTT_HOLD_FRAMES) * FRAME);
    if (quiet * FRAME_MS >= UTT_END_SILENCE_MS) {
      if (speech * FRAME_MS >= UTT_MIN_SPEECH_MS) break;
      s_shortFrom = base + start * FRAME;
      s_shortTo = base + (i - quiet + 1) * FRAME;
      s_hasShort = true;
      start = -1;  // короткий стук, а не речь — ждём дальше
      loudRun = 0;
      setCapture(Backend::PhraseState::Waiting);
      upAbort();
    }
    if (start >= 0 && (i - start) * FRAME_MS >= UTT_MAX_MS) break;
  }
  if (start < 0) {
    r.silence = true;
    return false;
  }

  const size_t first = firstFrame(start);
  const size_t last = min(i, i - quiet + UTT_TAIL_FRAMES);  // 200 мс тишины после речи
  from = first * FRAME;
  count = (last - first) * FRAME;
  s_capDurMs = count * 1000 / AUDIO_SAMPLE_RATE;
  s_capEndMs = millis();
  s_capFrom = base + start * FRAME;
  s_capTo = base + (i - quiet + 1) * FRAME;
  setCapture(Backend::PhraseState::Recorded);
  Console::printf("[SRV] фраза %.1f с, речь через %d мс (шум %.0f, порог %.0f, пик %.0f)\n",
                  (float)count / AUDIO_SAMPLE_RATE, (start - back) * (int)FRAME_MS, noise, thr, peak);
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

// Соединения с сервером живут между запросами (keep-alive): через интернет
// новое TLS-рукопожатие стоит ~2,5 с. У каждого адреса свой HTTPClient:
// при смене адреса HTTPClient рвёт соединение. Соединений два — обычное и
// TLS (slot 0/1); bound[] — к какому адресу каждое подключено.
// HTTPClient::begin() не сбрасывает заголовки прошлого запроса (в том числе
// Content-Length) — это делает только end(), а он заодно может закрыть
// соединение. Без сброса GET после POST уходит с длиной тела, которого нет,
// и сервер ждёт его до таймаута — из-за этого раньше и не работал keep-alive.
struct Http : HTTPClient {
  void reset() { clear(); }

  // Запрос, тело которого ещё пишется (Transfer-Encoding: chunked): заголовки
  // сейчас, куски — chunk(), конец и ответ — finishChunked(). Дальше ответ
  // читается как обычно (header(), getSize(), getStreamPtr()). 0 — заголовки ушли
  int startChunked() {
    for (auto &h : _currentHeaders) h.value.clear();
    if (!connect()) return HTTPC_ERROR_CONNECTION_REFUSED;
    addHeader("Transfer-Encoding", "chunked");
    return sendHeader("POST") ? 0 : HTTPC_ERROR_SEND_HEADER_FAILED;
  }
  // Кусок — одной записью: «размер, данные, CRLF» тремя мелкими записями
  // попадали под алгоритм Нейгла (ждать подтверждения перед мелким пакетом), а
  // через интернет давали три TLS-записи вместо одной
  bool chunk(const uint8_t *data, size_t n) {
    static uint8_t *out = nullptr;
    static size_t cap = 0;
    if (cap < n + 16) {
      free(out);
      out = static_cast<uint8_t *>(ps_malloc(n + 16));
      cap = out ? n + 16 : 0;
      if (!out) return false;
    }
    const int k = snprintf(reinterpret_cast<char *>(out), 12, "%x\r\n", (unsigned)n);
    memcpy(out + k, data, n);
    memcpy(out + k + n, "\r\n", 2);
    return writeAll(out, k + n + 2);
  }
  int finishChunked() {
    if (!writeAll(reinterpret_cast<const uint8_t *>("0\r\n\r\n"), 5)) return HTTPC_ERROR_SEND_PAYLOAD_FAILED;
    return handleHeaderResponse();
  }

 private:
  bool writeAll(const uint8_t *d, size_t n) {
    while (n) {
      if (!_client || !_client->connected()) return false;
      const size_t w = _client->write(d, n);
      if (!w) return false;
      d += w;
      n -= w;
    }
    return true;
  }
};

struct Session {
  NetworkClient plain;
  NetworkClientSecure secure;
  Http hc[2];                     // по адресу: LOCAL, REMOTE
  String bound[2];                // slot → адрес, к которому подключено
  uint32_t lastUse[2] = {0, 0};   // slot → когда закончился последний обмен
  Endpoints ep;
  int target = -1;  // по какому адресу пришёл ответ
  int cur = LOCAL;  // адрес текущего запроса
  bool reused = false;  // текущий запрос пошёл по уже открытому соединению
  uint32_t audioLeft = 0;  // байт голоса в ответе, ещё не прочитанных (X-Sfera-Inline)
  uint32_t sentBytes = 0;  // тело запроса по сети
  bool hung = false;       // последний неудачный запрос дошёл, а ответа не дождались
  bool mulawUp = false, mulawDown = false;  // в каком виде они шли
  String mulawOk[2];  // адрес, который уже ответил голосом в µ-law (новый сервер)

  Session() {
    secure.setCACert(kServerRootCA);
    secure.setHandshakeTimeout(15);
    static const char *kHeaders[] = {"X-Sfera-Json-Length", "X-Sfera-Audio"};
    for (Http &h : hc) {
      h.setReuse(true);
      h.collectHeaders(kHeaders, 2);
    }
  }

  static bool isTls(const String &base) { return base.startsWith("https://"); }
  int slot(int t) const { return isTls(ep.base[t]) ? 1 : 0; }
  NetworkClient &client(int t) { return slot(t) ? static_cast<NetworkClient &>(secure) : plain; }
  HTTPClient &http() { return hc[cur]; }
  static uint32_t keepMs(int s) { return s ? SERVER_KEEPALIVE_TLS_MS : SERVER_KEEPALIVE_MS; }

  // Открытое соединение к адресу t, которое ещё можно использовать
  bool ready(int t) {
    const int s = slot(t);
    return bound[s].length() && bound[s] == ep.base[t] && millis() - lastUse[s] < keepMs(s) &&
           client(t).connected();
  }

  bool begin(int t, const String &path) {
    cur = t;
    const int s = slot(t);
    NetworkClient &c = client(t);
    hc[t].reset();
    reused = ready(t);
    // Сервер закрыл соединение или оно к другому адресу — сбросить TLS-контекст:
    // иначе повторное подключение того же NetworkClientSecure виснет
    if (!reused) c.stop();
    bound[s] = ep.base[t];
    if (!hc[t].begin(c, ep.base[t] + path)) return false;
    // Дома сервер рядом: долго ждать подключения незачем, лучше сразу
    // попробовать адрес через интернет
    hc[t].setConnectTimeout(s ? 8000 : 1500);
    if (ep.key.length()) hc[t].addHeader("X-Sfera-Key", ep.key);
    return true;
  }

  // Ответ прочитан целиком — соединение остаётся для следующего запроса
  void done() {
    hc[cur].end();
    lastUse[slot(cur)] = millis();
  }

  void drop(int t) {
    hc[t].end();
    const int s = slot(t);
    (s ? static_cast<NetworkClient &>(secure) : plain).stop();
    bound[s] = "";
  }

  // Простаивающее соединение закрыть: сервер всё равно закроет его сам, а
  // TLS держит ~40 КБ памяти
  void expire() {
    for (int s : {0, 1}) {
      if (bound[s].length() && millis() - lastUse[s] >= keepMs(s)) {
        (s ? static_cast<NetworkClient &>(secure) : plain).stop();
        bound[s] = "";
      }
    }
  }
};

// --- Подключение заранее ---------------------------------------------------------
// Пока человек говорит фразу, TLS-соединение устанавливается в отдельной
// задаче — к концу фразы оно уже готово, и запрос уходит сразу.
struct Warm {
  Session *ss = nullptr;
  String host;
  uint16_t port = 443;
  SemaphoreHandle_t done = nullptr;
  bool running = false;
  bool ok = false;
  uint32_t t0 = 0, ms = 0;
  bool tls = true;
} s_warm;

void warmTask(void *) {
  s_warm.ok = s_warm.tls ? s_warm.ss->secure.connect(s_warm.host.c_str(), s_warm.port, 8000)
                         : s_warm.ss->plain.connect(s_warm.host.c_str(), s_warm.port, 1500);
  s_warm.ms = millis() - s_warm.t0;
  xSemaphoreGive(s_warm.done);
  vTaskDelete(nullptr);
}

// «https://host[:port][/…]» → host, port
bool hostPort(const String &base, String &host, uint16_t &port) {
  const int p = base.indexOf("://");
  if (p < 0) return false;
  host = base.substring(p + 3);
  const int slash = host.indexOf('/');
  if (slash >= 0) host.remove(slash);
  port = Session::isTls(base) ? 443 : 80;
  const int colon = host.lastIndexOf(':');
  if (colon > 0) {
    port = host.substring(colon + 1).toInt();
    host.remove(colon);
  }
  return host.length() && port;
}

// Ответ с голосом внутри (X-Sfera-Inline): строка JSON, \n, PCM
bool readInline(Session &ss, String &resp, Result &r) {
  const int jsonLen = ss.http().header("X-Sfera-Json-Length").toInt();
  const int total = ss.http().getSize();
  const int pcmLen = total - jsonLen;  // байт голоса: 2 на отсчёт, в µ-law — 1
  const int bps = ss.mulawDown ? 1 : 2;
  if (jsonLen <= 0 || jsonLen > 8192 || pcmLen < 0 || pcmLen > SERVER_MAX_REPLY_S * AUDIO_SAMPLE_RATE * bps) {
    snprintf(r.error, sizeof(r.error), "ответ сервера: JSON %d из %d байт", jsonLen, total);
    return false;
  }
  NetworkClient *s = ss.http().getStreamPtr();
  std::unique_ptr<char[]> head(new char[jsonLen + 1]);
  if (readExact(s, reinterpret_cast<uint8_t *>(head.get()), jsonLen) != (size_t)jsonLen) {
    fail(r, "ответ сервера оборвался");
    return false;
  }
  head[jsonLen] = 0;
  resp = head.get();
  // Голос читает pump() уже после того, как ответ отдан колонке: он звучит,
  // пока скачивается
  ss.audioLeft = pcmLen >= 2 ? pcmLen : 0;
  return true;
}

// Голос ответа из соединения — в поток, который уже играет. Возвращает
// прочитанные байты; соединение пригодно дальше, только если прочитано всё.
size_t pump(Session &ss, AudioStream *st) {
  NetworkClient *s = ss.http().getStreamPtr();
  static uint8_t chunk[1024];  // µ-law до раскодировки
  auto *dst = reinterpret_cast<uint8_t *>(st->pcm);
  const size_t total = ss.audioLeft;
  size_t got = 0;
  uint32_t last = millis();
  while (got < total && !st->abandoned && millis() - last < 10000) {
    const int a = s->available();
    if (a > 0) {
      size_t n;
      if (ss.mulawDown) {
        n = s->readBytes(chunk, min({(size_t)a, sizeof(chunk), total - got}));
        for (size_t k = 0; k < n; k++) st->pcm[got + k] = Mulaw::decode(chunk[k]);
        got += n;
        st->filled = got;
      } else {
        n = s->readBytes(dst + got, min((size_t)a, total - got));
        got += n;
        st->filled = got / 2;
      }
      last = millis();
    } else if (!s->connected()) {
      break;
    } else {
      vTaskDelay(pdMS_TO_TICKS(2));
    }
  }
  ss.audioLeft = total - got;
  return got;
}

void markWorked(int target) {
  // Срок новой попытки дома — с момента, как ушли на интернет, а не с каждого
  // удачного запроса через него: иначе при частых запросах (опрос бота, фразы)
  // колонка так и не возвращалась домой
  static constexpr uint32_t kRetryMs[] = SERVER_LOCAL_RETRY_MS;
  constexpr uint8_t kLast = sizeof(kRetryMs) / sizeof(kRetryMs[0]) - 1;
  if (target == LOCAL) {
    s_localRetries = 0;
  } else if (s_prefer != REMOTE || (int32_t)(millis() - s_localRetryAt) >= 0) {
    const uint8_t k = min<uint8_t>(s_localRetries, kLast);
    s_localRetryAt = millis() + kRetryMs[k];
    s_localRetries = k + 1;
  }
  s_prefer = target;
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

// Ответ 200 на запрос по адресу t: JSON (и голос в том же ответе)
bool accept(Session &ss, int t, String &resp, Result &r) {
  ss.target = t;
  markWorked(t);
  ss.mulawDown = ss.http().header("X-Sfera-Audio") == "mulaw";
  // Понимает ли сервер µ-law, видно только по ответам с голосом: ответ без
  // него (опрос бота) не должен сбрасывать знание
  if (ss.slot(t) == 1 && ss.http().hasHeader("X-Sfera-Audio")) ss.mulawOk[t] = ss.mulawDown ? ss.ep.base[t] : String();
  if (ss.http().hasHeader("X-Sfera-Json-Length")) return readInline(ss, resp, r);
  resp = ss.http().getString();
  return true;
}

void reject(Session &ss, int t, int code, Result &r) {
  // 502–504 — от Tailscale Funnel: сервер за ним не работает
  ss.hung = code == HTTPC_ERROR_READ_TIMEOUT;
  r.noServer = code < 0 || (code >= 502 && code <= 504);
  if (code < 0) snprintf(r.error, sizeof(r.error), "%s: %s", kTargetName[t], HTTPClient::errorToString(code).c_str());
  else if (code == 401) snprintf(r.error, sizeof(r.error), "%s: неверный ключ (server key)", kTargetName[t]);
  else snprintf(r.error, sizeof(r.error), "%s: сервер ответил HTTP %d", kTargetName[t], code);
  ss.drop(t);
}

// audio — тело запроса это фраза (PCM 16 бит): через интернет она уходит в
// µ-law, если сервер по этому адресу его уже понимает
bool post(Session &ss, const char *path, const char *ctype, const uint8_t *data, size_t len, String &resp,
          Result &r, bool audio = false, uint32_t timeoutMs = SERVER_TIMEOUT_MS) {
  std::unique_ptr<uint8_t, void (*)(void *)> mulawBody(nullptr, free);
  int targets[2], n;
  order(ss.ep, targets, n);
  if (!n) {
    fail(r, "сервер не задан");
    return false;
  }
  for (int i = 0; i < n; i++) {
    const int t = targets[i];
    int code = 0;
    // µ-law — только через интернет: дома сеть быстрая, а 16 бит точнее.
    // Голос ответа просим в µ-law всегда (старый сервер заголовок не знает и
    // пришлёт PCM), а фразу шлём в µ-law, только когда сервер уже ответил в нём.
    const bool tls = ss.slot(t) == 1;
    ss.mulawUp = audio && tls && ss.mulawOk[t] == ss.ep.base[t];
    if (ss.mulawUp && !mulawBody) {
      mulawBody.reset(static_cast<uint8_t *>(ps_malloc(len / 2)));
      if (mulawBody) Mulaw::encode(reinterpret_cast<const int16_t *>(data), mulawBody.get(), len / 2);
      else ss.mulawUp = false;
    }
    const uint8_t *body = ss.mulawUp ? mulawBody.get() : data;
    const size_t bodyLen = ss.mulawUp ? len / 2 : len;
    for (int attempt = 0; attempt < 2; attempt++) {
      if (!ss.begin(t, path)) {
        code = HTTPC_ERROR_CONNECTION_REFUSED;
        break;
      }
      ss.http().setTimeout(timeoutMs);
      ss.http().addHeader("Content-Type", ss.mulawUp ? "audio/basic" : ctype);
      // Голос — в том же ответе: без второго запроса (через интернет это
      // лишнее TLS-рукопожатие, ~2,5 с). Старый сервер заголовок не знает и
      // отвечает как раньше — тогда голос скачивается отдельно.
      ss.http().addHeader("X-Sfera-Inline", "1");
      if (tls) ss.http().addHeader("X-Sfera-Accept-Audio", "mulaw");
      const uint32_t sent = millis();
      code = ss.http().POST(const_cast<uint8_t *>(body), bodyLen);
      // Открытое соединение сервер мог как раз закрыть по простою: запрос до
      // него не дошёл (ошибка сразу, а не после ожидания) — повторить по новому
      const bool lost = code == HTTPC_ERROR_SEND_HEADER_FAILED || code == HTTPC_ERROR_SEND_PAYLOAD_FAILED ||
                        code == HTTPC_ERROR_NOT_CONNECTED || code == HTTPC_ERROR_CONNECTION_LOST;
      if (attempt == 0 && ss.reused && lost && millis() - sent < 3000) {
        Console::printf("[SRV] %s: соединение уже закрыто, подключаюсь заново\n", kTargetName[t]);
        ss.drop(t);
        continue;
      }
      break;
    }
    if (code == 200) {
      ss.sentBytes = bodyLen;
      return accept(ss, t, resp, r);
    }
    reject(ss, t, code, r);
    // На другой адрес — только если до этого не подключились вовсе: иначе
    // сервер фразу уже получил
    if (code != HTTPC_ERROR_CONNECTION_REFUSED) return false;
    if (i + 1 < n) Console::printf("[SRV] %s — нет связи, пробую %s\n", kTargetName[t], kTargetName[targets[i + 1]]);
  }
  return false;
}

bool download(Session &ss, const char *path, Result &r) {
  if (ss.target < 0) return false;
  // По тому же соединению, что и запрос (begin() сбрасывает его заголовки)
  if (!ss.begin(ss.target, path)) return false;
  ss.http().setTimeout(10000);
  const int code = ss.http().GET();
  const int len = ss.http().getSize();
  if (code != 200 || len <= 0 || len > SERVER_MAX_REPLY_S * AUDIO_SAMPLE_RATE * 2) {
    snprintf(r.error, sizeof(r.error), "голос ответа: HTTP %d, %d байт", code, len);
    return false;
  }
  auto *pcm = static_cast<uint8_t *>(ps_malloc(len));
  if (!pcm) {
    fail(r, "нет памяти под голос ответа");
    return false;
  }
  NetworkClient *s = ss.http().getStreamPtr();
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
    // Второй запрос — по тому же соединению: видно, сколько стоит подключение
    for (int pass = 0; pass < 2; pass++) {
      const uint32_t t0 = millis();
      if (!ss.begin(t, "/v1/health")) {
        Console::printf("[SRV] %s %s: неверный адрес\n", kTargetName[t], ss.ep.base[t].c_str());
        break;
      }
      const bool reused = ss.reused;
      ss.http().setTimeout(8000);
      const int code = ss.http().GET();
      if (code != 200) {
        Console::printf("[SRV] %s %s не отвечает: %s\n", kTargetName[t], ss.ep.base[t].c_str(),
                        code < 0 ? HTTPClient::errorToString(code).c_str() : String(code).c_str());
        ss.drop(t);
        break;
      }
      String body = ss.http().getString();
      body.trim();
      ss.done();
      const unsigned long ms = millis() - t0;
      if (pass == 0) {
        Console::printf("[SRV] %s %s (%lu мс%s): %s\n", kTargetName[t], ss.ep.base[t].c_str(), ms,
                        reused ? ", открытое соединение" : "", body.c_str());
        if (ss.ep.key.length() && body.indexOf("\"city\"") < 0) Console::printf("[SRV]   ключ не подошёл\n");
      } else {
        Console::printf("[SRV]   повторный запрос: %lu мс (%s)\n", ms,
                        reused ? "по тому же соединению" : "соединение не сохранилось");
      }
    }
  }
  if (!any) Console::printf("[SRV] сервер не задан: server <IP MiniPC> и/или server remote https://…\n");
  Console::printf("[SRV] ключ доступа: %s; сейчас запросы идут %s\n", ss.ep.key.length() ? "задан" : "не задан",
                  kTargetName[s_prefer.load()]);
}

// Замеры одного запроса для лога: где уходит время ответа
struct Timing {
  uint32_t upBytes = 0, downBytes = 0;
  uint32_t decideMs = 0;    // от конца записи до решения «на сервер»
  uint32_t postMs = 0;      // отправка + обработка на сервере + JSON ответа
  uint32_t downloadMs = 0;  // загрузка голоса ответа
  int sttEarly = 0;  // распознавание, прошедшее до решения платы (в stt не входит)
  int stt = -1, rules = -1, llm = -1, reply = -1, tts = -1;  // timing_ms сервера
  bool reused = false;  // запрос пошёл по уже открытому соединению
  bool mulawUp = false, mulawDown = false;  // фраза / голос ответа в µ-law
  bool streamed = false;  // фраза уходила, пока человек говорил
  uint32_t early = 0;     // байт фразы, ушедших до решения отправить её (по ходу записи)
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
  r.ask = doc["ask"] | false;
  JsonObject s = doc["slots"];
  r.hasTime = s["hour"].is<int>();
  r.all = s["all"] | false;
  r.hour = s["hour"] | 0;
  r.minute = s["minute"] | 0;
  r.second = s["second"] | 0;
  strlcpy(r.day, s["day"] | "", sizeof(r.day));
  r.seconds = s["seconds"] | 0;
  r.level = s["level"] | 0;
  r.steps = s["steps"] | 0;
  strlcpy(r.note, s["text"] | "", sizeof(r.note));
  strlcpy(r.tz, doc["tz"] | "", sizeof(r.tz));
  strlcpy(r.radioPath, s["stream"] | "", sizeof(r.radioPath));
  strlcpy(r.station, s["name"] | "", sizeof(r.station));
  JsonObject t = doc["timing_ms"];
  tm.stt = t["stt"] | -1;
  tm.sttEarly = t["stt_early"] | 0;
  tm.rules = t["rules"] | -1;
  tm.llm = t["llm"] | -1;
  tm.reply = t["reply"] | -1;
  tm.tts = t["tts"] | -1;
  if (ss.audioLeft) {  // голос идёт в том же ответе — его прочитает pump()
    tm.mulawDown = ss.mulawDown;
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
  // Для фразы — от конца записи: решение платы (модель досматривает фразу) и запрос
  char decide[64] = "";
  if (tm.decideMs) snprintf(decide, sizeof(decide), " (из них решение платы %lu мс)", (unsigned long)tm.decideMs);
  Console::printf("[SRV] ответ через %lu мс после фразы%s, голос докачан ещё через %lu мс:\n",
                  (unsigned long)(tm.decideMs + tm.postMs), decide, (unsigned long)tm.downloadMs);
  char sttEarly[48] = "";
  if (tm.sttEarly > 0) snprintf(sttEarly, sizeof(sttEarly), " + %d заранее", tm.sttEarly);
  char early[64] = "";  // кириллица — 2 байта на букву
  if (tm.streamed) snprintf(early, sizeof(early), ", %lu КБ ушли заранее", (unsigned long)(tm.early + 1023) / 1024);
  Console::printf("[SRV]   запрос %lu мс (%s): отправка %lu КБ%s%s и сеть ~%d мс, сервер %d мс "
                  "(распознавание %s%s, правила %s, LLM %s, текст %s, голос %s)\n",
                  (unsigned long)tm.postMs, tm.reused ? "открытое соединение" : "новое соединение",
                  (unsigned long)(tm.upBytes + 1023) / 1024, tm.mulawUp ? " µ-law" : "", early, net, server,
                  part(tm.stt).c_str(), sttEarly, part(tm.rules).c_str(), part(tm.llm).c_str(), part(tm.reply).c_str(),
                  part(tm.tts).c_str());
  if (tm.downBytes) {
    Console::printf("[SRV]   голос ответа %lu КБ%s: %lu мс (%.0f КБ/с)\n", (unsigned long)(tm.downBytes + 1023) / 1024,
                    tm.mulawDown ? " µ-law" : "", (unsigned long)tm.downloadMs, tm.downloadMs ? tm.downBytes / 1.024f / tm.downloadMs : 0.0f);
  }
}

// Подключиться заранее, пока человек ещё не начал говорить: через интернет
// это TLS-рукопожатие (~2,5 с), дома — TCP, обычно миллисекунды, но
// потерянный при слабом Wi-Fi пакет подключения стоит 1–2 с, и тогда фраза
// не начинала уходить на сервер, пока человек говорил. Пока идёт
// подключение, Session трогает только warmTask.
void startWarm(Session &ss) {
  int targets[2], n;
  order(ss.ep, targets, n);
  if (!n) return;
  const int t = targets[0];
  if (ss.ready(t)) return;
  if (!hostPort(ss.ep.base[t], s_warm.host, s_warm.port)) return;
  // Адрес — в HTTPClient до подключения: при смене адреса он рвёт
  // уже открытое соединение
  ss.begin(t, "/");
  if (!s_warm.done) s_warm.done = xSemaphoreCreateBinary();
  s_warm.ss = &ss;
  s_warm.ok = false;
  s_warm.tls = Session::isTls(ss.ep.base[t]);
  s_warm.t0 = millis();
  s_warm.running = xTaskCreatePinnedToCore(warmTask, "tls", 12288, nullptr, 1, nullptr, 0) == pdPASS;
}

void finishWarm(Session &ss) {
  if (!s_warm.running) return;
  xSemaphoreTake(s_warm.done, portMAX_DELAY);
  s_warm.running = false;
  const int slot = s_warm.tls ? 1 : 0;
  if (s_warm.ok) {
    // простой считается с подключения: сервер закрывает молчащее соединение
    // через несколько секунд, даже если запросов по нему ещё не было
    ss.lastUse[slot] = s_warm.t0 + s_warm.ms;
    // дома подключение обычно мгновенное — в лог только долгое
    if (s_warm.tls || s_warm.ms >= 300)
      Console::printf("[SRV] соединение %s готово заранее (%lu мс)\n", s_warm.tls ? "через интернет" : "дома",
                      (unsigned long)s_warm.ms);
  } else {
    if (s_warm.tls) ss.secure.stop();
    else ss.plain.stop();
    ss.bound[slot] = "";
    Console::printf("[SRV] подключиться заранее не вышло (%lu мс)\n", (unsigned long)s_warm.ms);
  }
}

// Соединение (с TLS-контекстом в несколько КБ) — не на стеке задачи
Session *s_session = nullptr;

// --- Фраза на сервер во время записи (этап 12) -------------------------------------
// Как только началась речь, отдельная задача открывает POST /v1/utterance с
// телом по кускам (chunked) и шлёт звук, пока человек говорит. К концу фразы
// на сервере почти всё: остаётся конец тела, и сервер сразу распознаёт.
// Заминка Wi-Fi прячется в речи, а не добавляется к ответу.
// Ложное начало (стук) — запрос обрывается; плата сама выполнила команду —
// тоже. Если поток не удался, фраза уходит целиком, как раньше (post()).
struct Uplink {
  Session *ss = nullptr;  // задан на время записи фразы
  const int16_t *buf = nullptr;
  size_t from = 0;                // первый отсчёт фразы в buf
  size_t early = 0;               // отсчётов ушло к концу записи (upEnd)
  std::atomic<size_t> ready{0};   // до какого отсчёта buf можно слать
  std::atomic<size_t> sent{0};    // отсчётов отправлено (с from)
  std::atomic<bool> last{false};  // больше ready не вырастет
  std::atomic<bool> abort{false};
  bool open = false;  // запрос начат, соединение занято им (после join)
  bool ok = false;    // всё, что дошло до ready, отправлено (после join)
  bool stalled = false;  // сервер перестал принимать: соединение есть, данные не уходят (после join)
  int target = -1;
  bool mulaw = false;
  bool reused = false;
  bool running = false;
  SemaphoreHandle_t done = nullptr;
} s_up;

// Метка конца фразы после звука: по ней сервер сразу начинает распознавать, пока
// плата ещё решает (~0,8 с), нужен ли он ей. Та же строка — END_MARK в
// server/sfera_server/app.py. Старый сервер примет её за 1 мс шума.
constexpr char kEndMark[] = "SFERA-PHRASE-END";

constexpr size_t UP_CHUNK = AUDIO_SAMPLE_RATE / 5;    // кусок до 200 мс
constexpr size_t UP_MIN = AUDIO_SAMPLE_RATE / 10;     // и не меньше 100 мс, пока фраза идёт
// Кусок не ушёл за столько мс — сервер завис, а не связь оборвалась (обрыв виден
// сразу). NetworkClient::write сдаётся через 10 с без единого отправленного байта
constexpr uint32_t UP_STALL_MS = 8000;

// Начать запрос по первому адресу, до которого удалось подключиться
bool openStream(Session &ss, Uplink &u) {
  int targets[2], n;
  order(ss.ep, targets, n);
  for (int i = 0; i < n; i++) {
    const int t = targets[i];
    for (int attempt = 0; attempt < 2; attempt++) {
      if (!ss.begin(t, "/v1/utterance")) return false;
      const bool tls = ss.slot(t) == 1;
      u.mulaw = tls && ss.mulawOk[t] == ss.ep.base[t];
      ss.http().setTimeout(SERVER_TIMEOUT_MS);
      ss.http().addHeader("Content-Type", u.mulaw ? "audio/basic" : "application/octet-stream");
      ss.http().addHeader("X-Sfera-Inline", "1");
      ss.http().addHeader("X-Sfera-End-Mark", "1");
      if (tls) ss.http().addHeader("X-Sfera-Accept-Audio", "mulaw");
      const int code = ss.hc[t].startChunked();
      if (code == 0) {
        u.target = t;
        u.reused = ss.reused;
        return true;
      }
      ss.drop(t);
      // открытое соединение сервер мог как раз закрыть по простою
      if (code == HTTPC_ERROR_SEND_HEADER_FAILED && ss.reused && attempt == 0) continue;
      if (code != HTTPC_ERROR_CONNECTION_REFUSED) return false;
      break;
    }
  }
  return false;
}

void uplinkTask(void *) {
  Uplink &u = s_up;
  Session &ss = *u.ss;
  finishWarm(ss);  // TLS-подключение заранее — оно и пригодится
  u.open = !u.abort && openStream(ss, u);
  u.ok = u.open;
  static uint8_t mu[UP_CHUNK];
  while (u.ok && !u.abort) {
    const bool fin = u.last.load();
    const size_t at = u.from + u.sent;
    const size_t avail = u.ready.load() > at ? u.ready.load() - at : 0;
    const uint32_t t0 = millis();
    if (!avail && fin) {
      u.ok = ss.hc[u.target].chunk(reinterpret_cast<const uint8_t *>(kEndMark), sizeof(kEndMark) - 1);
      u.stalled = !u.ok && millis() - t0 >= UP_STALL_MS;
      break;
    }
    if (avail < (fin ? 1 : UP_MIN)) {
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    const size_t n = min(avail, UP_CHUNK);
    const int16_t *src = u.buf + at;
    bool w;
    if (u.mulaw) {
      Mulaw::encode(src, mu, n);
      w = ss.hc[u.target].chunk(mu, n);
    } else {
      w = ss.hc[u.target].chunk(reinterpret_cast<const uint8_t *>(src), n * sizeof(int16_t));
    }
    if (!w) {
      u.stalled = millis() - t0 >= UP_STALL_MS;
      Console::printf("[SRV] %s: %s посреди фразы\n", kTargetName[u.target],
                      u.stalled ? "сервер перестал принимать данные" : "связь оборвалась");
      u.ok = false;
      break;
    }
    u.sent += n;
  }
  xSemaphoreGive(u.done);
  vTaskDelete(nullptr);
}

void upJoin() {
  if (!s_up.running) return;
  s_up.last = true;
  xSemaphoreTake(s_up.done, portMAX_DELAY);
  s_up.running = false;
}

// Начатый запрос не нужен: оборвать (сервер увидит обрыв и фразу выбросит)
void upDiscard() {
  s_up.abort = true;
  upJoin();
  if (s_up.open) s_up.ss->drop(s_up.target);
  s_up.open = s_up.ok = false;
}

void upAbort() {
  if (s_up.ss) upDiscard();
}

void upStart(const int16_t *buf, size_t from) {
  if (!SERVER_STREAM_UPLINK || !s_up.ss) return;
  upDiscard();
  if (!s_up.done) s_up.done = xSemaphoreCreateBinary();
  s_up.buf = buf;
  s_up.from = from;
  s_up.early = 0;
  s_up.ready = from;
  s_up.sent = 0;
  s_up.last = false;
  s_up.abort = false;
  s_up.stalled = false;
  s_up.target = -1;
  // ядро 0, как подключение заранее: на ядре 1 микрофон и модель команд
  s_up.running = xTaskCreatePinnedToCore(uplinkTask, "uplink", 12288, nullptr, 1, nullptr, 0) == pdPASS;
}

void upReady(size_t upto) {
  if (s_up.running && upto > s_up.ready.load()) s_up.ready = upto;
}

void upEnd(size_t upto) {
  if (!s_up.running) return;
  s_up.early = s_up.sent;
  upReady(upto);  // сначала граница, потом last: задача читает их в обратном порядке
  s_up.last = true;
}

// Плата решила, что фраза для сервера: закончить запрос. true — запрос
// завершён, ok — с ответом (иначе r.error). false — поток не удался (или его
// не было): фразу стоит отправить целиком.
bool upFinish(Session &ss, size_t from, size_t to, String &resp, Result &r, bool &ok, uint32_t &early) {
  ok = false;
  early = s_up.early * (s_up.mulaw ? 1 : 2);
  if (!s_up.running && !s_up.open) return false;
  if (s_up.from != from) {  // фраза началась не там, где поток (не должно быть)
    upDiscard();
    return false;
  }
  upJoin();  // хвост и метку конца задача досылает сама (upEnd)
  if (!s_up.ok || s_up.from + s_up.sent != to) {
    if (s_up.stalled) {  // целиком она не уйдёт тоже, только ждать ещё ~30 с
      r.noServer = true;
      snprintf(r.error, sizeof(r.error), "%s: сервер не принимает фразу", kTargetName[s_up.target]);
      upDiscard();
      return true;
    }
    upDiscard();
    return false;
  }
  const int t = s_up.target;
  s_up.open = false;
  ss.cur = t;
  ss.reused = s_up.reused;
  ss.mulawUp = s_up.mulaw;
  const uint32_t t0 = millis();
  const int code = ss.hc[t].finishChunked();
  if (code == 200) {
    ss.sentBytes = s_up.sent * (s_up.mulaw ? 1 : 2);
    ok = accept(ss, t, resp, r);
    return true;
  }
  reject(ss, t, code, r);
  // Ошибка сети — пусть уйдёт целиком. Ответ сервера окончательный, а зависший
  // сервер фразу уже получил: второй раз ждать столько же незачем
  return code > 0 || ss.hung || millis() - t0 >= UP_STALL_MS;
}

// Ждёт решения Assistant по записанной фразе. true — отправить на сервер.
bool waitDecision(uint32_t gen) {
  const uint32_t t0 = millis();
  while (millis() - t0 < PHRASE_DECIDE_TIMEOUT_MS) {
    if (stale(gen)) return false;
    if (s_decGen.load() == gen) return s_decSend.load() != 0;
    vTaskDelay(pdMS_TO_TICKS(10));
  }
  Console::printf("[SRV] решения по фразе нет — отправляю на сервер\n");
  return true;
}

void request(const Request &q) {
  Session &ss = *s_session;
  ss.ep = snapshot();
  ss.target = -1;
  ss.hung = false;
  ss.audioLeft = 0;
  ss.sentBytes = 0;
  ss.mulawUp = ss.mulawDown = false;
  if (q.type == Type::Health) {
    health(ss);
    return;
  }
  if (q.type == Type::EndDialog) {
    // Без ответа колонке: сервер лишь перестаёт ждать ответа на свой вопрос
    Result r{};
    String resp;
    const bool ok = post(ss, "/v1/dialog/end", "application/json", reinterpret_cast<const uint8_t *>("{}"), 2, resp, r,
                         false, SERVER_SERVICE_TIMEOUT_MS);
    Console::printf("[SRV] конец разговора → сервер %s\n", ok ? "знает" : r.error);
    if (ss.target >= 0) {
      if (ok) ss.done();
      else ss.drop(ss.target);
    }
    // Не дошло (соединение оборвано вместе с отменённой фразой) — повторить,
    // пока не начался новый разговор: иначе сервер ждал бы ответа на вопрос
    static int tries = 0;
    tries = ok ? 0 : tries + 1;
    if (tries >= 3) tries = 0;
    else if (!ok && !stale(q.gen)) {
      vTaskDelay(pdMS_TO_TICKS(500));
      if (!stale(q.gen)) xQueueSend(s_requests, &q, 0);
      else tries = 0;
    }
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
      startWarm(ss);  // TLS-рукопожатие — пока человек говорит
      s_up.ss = &ss;  // фраза пойдёт на сервер, пока записывается
      const bool got = capture(q.gen, r, buf, from, n);
      // Запись кончилась — хвост и метка конца уходят, не дожидаясь решения:
      // сервер распознаёт фразу, пока модель её досматривает
      if (got) upEnd(from + n);
      if (got && !waitDecision(q.gen)) {
        setCapture(Backend::PhraseState::Dropped);
        upDiscard();
        s_up.ss = nullptr;
        free(buf);
        return;  // короткую команду плата выполнила сама, или это был фон
      }
      if (n) {
        setCapture(Backend::PhraseState::Sent);
        t0 = millis();  // время ответа считаем от решения, а само решение — отдельно
        tm.decideMs = t0 - s_capEndMs.load();
        tm.upBytes = n * sizeof(int16_t);
        const bool streamed = s_up.running || s_up.open;
        if (upFinish(ss, from, from + n, resp, r, ok, tm.early)) {
          tm.streamed = true;
        } else {
          if (streamed) Console::printf("[SRV] по ходу фразы отправить не вышло — отправляю целиком\n");
          r.error[0] = 0;
          tm.early = 0;
          finishWarm(ss);
          ok = post(ss, "/v1/utterance", "application/octet-stream", reinterpret_cast<uint8_t *>(buf + from),
                    n * sizeof(int16_t), resp, r, true);
        }
      } else {
        upDiscard();
        setCapture(Backend::PhraseState::None);  // тишина, отмена или ошибка
      }
      s_up.ss = nullptr;
      free(buf);
      break;
    }
    case Type::Health:
    case Type::EndDialog:
    case Type::Release:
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
  tm.postMs = millis() - t0;
  tm.reused = ss.reused;
  tm.mulawUp = ss.mulawUp;
  if (ss.sentBytes) tm.upBytes = ss.sentBytes;
  if (ok) ok = parse(ss, resp, r, tm);
  // Голос в том же ответе — в поток: ответ уходит колонке сразу и звучит,
  // пока скачивается
  AudioStream *st = nullptr;
  if (ok && ss.audioLeft) {
    r.samples = ss.mulawDown ? ss.audioLeft : ss.audioLeft / 2;
    st = AudioStream::create(r.samples);
    if (st) {
      r.stream = st;
    } else {
      fail(r, "нет памяти под голос ответа");
      ok = false;
    }
  }
  if (!ok) {
    free(r.pcm);
    r.pcm = nullptr;
    r.samples = 0;
  }
  r.ok = ok;
  // Готовый текст (OTA, напоминание) колонка говорит сама — сообщать не о чем
  if (ok || q.type == Type::Say) r.noServer = false;
  if (stale(q.gen)) {  // отменили, пока шёл запрос: ответ не нужен
    if (ok) Console::printf("[SRV] ответ не нужен (отменён): «%s» → %s\n", r.text, r.intent);
    Backend::freeAudio(r);
  } else {
    if (ok) {
      Console::printf("[SRV] %s: «%s» → %s «%s»\n", kTargetName[ss.target < 0 ? 0 : ss.target], r.text,
                      r.intent, r.reply);
    }
    if (xQueueSend(s_results, &r, pdMS_TO_TICKS(1000)) != pdTRUE) Backend::freeAudio(r);
  }
  if (st) {
    // Колонка уже знает ответ: следующую фразу можно ставить в очередь, она
    // начнётся после загрузки (а запись — после того, как ответ доиграет)
    s_active = false;
    const uint32_t t1 = millis();
    tm.downBytes = pump(ss, st);
    tm.downloadMs = millis() - t1;
    if (ss.audioLeft && !st->abandoned) Console::printf("[SRV] голос ответа оборвался\n");
    st->finish();
  }
  // Ответ не дочитан — в соединении остались его байты, дальше его не
  // использовать. Неудачный запрос post() уже закрыл сам.
  if (ss.target >= 0) {
    if (ok && !ss.audioLeft) ss.done();
    else ss.drop(ss.target);
  }
  if (ok) printTiming(tm);
}

void process(const Request &q) {
  request(q);
  // Фразы не было, а подключение заранее ещё идёт: результат уже отдан,
  // теперь дождаться — соединение пригодится следующей фразе
  finishWarm(*s_session);
}

// --- Опрос сервера для бота Telegram (POST /v1/board) ---
// Раз в BOARD_POLL_MS, когда связь свободна: колонка сообщает версию и IP и
// забирает команду из бота. Первый удачный опрос после включения несёт
// "online": сервер пишет в Telegram «СФЕРА на связи!».
std::atomic<bool> s_boardNow{false};    // опросить сразу (есть отчёт для бота)
std::atomic<bool> s_cmdUpdate{false};   // бот попросил обновить прошивку
bool s_announced = false;
std::atomic<bool> s_homeNew{false};     // сервер прислал город для погоды без него
std::atomic<float> s_homeLat{0}, s_homeLon{0};
bool s_boardFailed = false;
uint32_t s_nextBoard = 0;
uint32_t s_boardEvery = BOARD_POLL_MS;  // сервер просит чаще, пока открыта страница настроек
String s_aecSent;                       // состояние AEC, о котором сервер уже знает
char s_report[400] = "";                // под s_addrMutex

void boardPoll() {
  Session &ss = *s_session;
  ss.ep = snapshot();
  ss.target = -1;
  ss.hung = false;
  ss.audioLeft = 0;
  ss.sentBytes = 0;
  ss.mulawUp = ss.mulawDown = false;

  char report[sizeof(s_report)];
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  strlcpy(report, s_report, sizeof(report));
  xSemaphoreGive(s_addrMutex);

  JsonDocument doc;
  doc["version"] = SFERA_VERSION_NUM;
  doc["env"] = SFERA_ENV;
  doc["ip"] = WiFi.localIP().toString();
  if (!s_announced) doc["online"] = true;
  if (report[0]) doc["report"] = report;
  const String aec = Aec::statusJson();
  doc["aec"] = serialized(aec);
  String body;
  serializeJson(doc, body);

  Result r{};
  String resp;
  const bool ok = post(ss, "/v1/board", "application/json", reinterpret_cast<const uint8_t *>(body.c_str()),
                       body.length(), resp, r, false, SERVER_SERVICE_TIMEOUT_MS);
  if (ss.target >= 0) {
    if (ok) ss.done();
    else ss.drop(ss.target);
  }
  if (!ok) {
    // Старый сервер без /v1/board или нет связи — писать один раз, не каждые 30 с
    if (!s_boardFailed) Console::printf("[SRV] опрос для Telegram не прошёл: %s\n", r.error);
    s_boardFailed = true;
    if (ss.hung) s_nextBoard = millis() + BOARD_POLL_HUNG_MS;
    return;
  }
  s_boardFailed = false;
  if (!s_announced) Console::printf("[SRV] сервер знает, что колонка на связи\n");
  s_announced = true;
  if (report[0]) {
    xSemaphoreTake(s_addrMutex, portMAX_DELAY);
    if (!strcmp(s_report, report)) s_report[0] = 0;  // новый отчёт за это время — оставить
    xSemaphoreGive(s_addrMutex);
  }
  s_aecSent = aec;
  JsonDocument ans;
  if (deserializeJson(ans, resp)) return;
  // Сервер просит опрашивать чаще (открыта страница настроек), не реже 30 с
  const int next = ans["next"] | 0;
  s_boardEvery = next > 0 ? constrain(next * 1000, 1000, BOARD_POLL_MS) : BOARD_POLL_MS;
  if (ans["geo"]["lat"].is<float>() && ans["geo"]["lon"].is<float>()) {
    s_homeLat = ans["geo"]["lat"].as<float>();
    s_homeLon = ans["geo"]["lon"].as<float>();
    s_homeNew = true;
  }
  const char *cmd = ans["cmd"] | "";
  if (!strcmp(cmd, "update")) {
    Console::printf("[SRV] команда из Telegram: обновить прошивку\n");
    s_cmdUpdate = true;
  } else if (!strcmp(cmd, "aec_cal")) {
    Console::printf("[SRV] команда со страницы настроек: замерить задержку AEC\n");
    Aec::calibrate();
    s_boardNow = true;  // сразу сообщить «идёт замер»
  } else if (!strcmp(cmd, "aec_on") || !strcmp(cmd, "aec_off")) {
    Aec::setEnabled(!strcmp(cmd, "aec_on"));
    s_boardNow = true;
  } else if (!strcmp(cmd, "aec_delay")) {
    Aec::setDelayMs(ans["value"] | 0);
    Aec::setEnabled(true);
    s_boardNow = true;
  }
}

void maybeBoardPoll() {
  if (!Backend::ready()) return;
  const uint32_t now = millis();
  // Состояние AEC изменилось (замер закончился) — сообщить сразу
  if (s_announced && Aec::statusJson() != s_aecSent) s_boardNow = true;
  if (!s_boardNow && s_nextBoard && (int32_t)(now - s_nextBoard) < 0) return;
  s_boardNow = false;
  s_nextBoard = now + s_boardEvery;
  boardPoll();
}

// --- Голос напоминания — в файл -----------------------------------------------
struct SaveJob {
  char body[256];  // JSON для /v1/say
  char path[32];
} s_save;
std::atomic<uint8_t> s_saveState{(uint8_t)Backend::SaveState::None};
std::atomic<bool> s_saveWaiting{false};  // задание ждёт свободной связи

bool saveVoiceNow() {
  Session &ss = *s_session;
  ss.ep = snapshot();
  ss.target = -1;
  ss.hung = false;
  ss.audioLeft = 0;
  ss.sentBytes = 0;
  ss.mulawUp = ss.mulawDown = false;
  Result r{};
  String resp;
  bool ok = post(ss, "/v1/say", "application/json", reinterpret_cast<const uint8_t *>(s_save.body),
                 strlen(s_save.body), resp, r, false, SERVER_SERVICE_TIMEOUT_MS);
  if (ok && !ss.audioLeft) {
    fail(r, "в ответе нет голоса");
    ok = false;
  }
  AudioStream *st = nullptr;
  if (ok) {
    st = AudioStream::create(ss.mulawDown ? ss.audioLeft : ss.audioLeft / 2);
    if (!st) fail(r, "нет памяти под голос");
    ok = st;
  }
  if (ok) {
    pump(ss, st);
    ok = !ss.audioLeft;
    if (!ok) fail(r, "голос оборвался");
  }
  if (ss.target >= 0) {
    if (ok) ss.done();
    else ss.drop(ss.target);
  }
  if (ok) {
    // Через временный файл: оборвётся питание — половины фразы не останется
    LittleFS.mkdir(REMINDER_DIR);
    const char *tmp = REMINDER_DIR "/tmp";
    File f = LittleFS.open(tmp, "w");
    static uint8_t chunk[1024];
    const size_t n = st->filled;
    size_t at = 0;
    while (f && at < n) {
      const size_t k = min(sizeof(chunk), n - at);
      Mulaw::encode(st->pcm + at, chunk, k);
      if (f.write(chunk, k) != k) break;
      at += k;
    }
    if (f) f.close();
    ok = at == n && LittleFS.rename(tmp, s_save.path);
    if (!ok) {
      LittleFS.remove(tmp);
      fail(r, "не записать в память");
    }
  }
  if (st) {
    st->drop();
    st->finish();
  }
  if (!ok) Console::printf("[SRV] голос напоминания не сохранён: %s\n", r.error);
  return ok;
}

std::atomic<int> s_quiet{0};           // сколько Backend::Quiet живо: сами на сервер не ходим
std::atomic<bool> s_released{false};  // соединения для него закрыты

void serverTask(void *) {
  static Request q;  // большая структура — не на стеке задачи
  for (;;) {
    // Ждём запрос не дольше 2 с; свободное время — для опроса /v1/board
    if (xQueueReceive(s_requests, &q, pdMS_TO_TICKS(s_boardNow ? 200 : 2000)) != pdTRUE) {
      s_session->expire();
      if (s_quiet) continue;
      maybeBoardPoll();
      // Запись во flash на миг останавливает обе половины чипа — не под звук
      if (s_saveWaiting && !uxQueueMessagesWaiting(s_requests) && !AudioOut::isBusy() && !AudioOut::liveOn()) {
        s_saveWaiting = false;
        s_saveState = (uint8_t)(Backend::ready() && saveVoiceNow() ? Backend::SaveState::Done : Backend::SaveState::Failed);
      }
      continue;
    }
    if (q.type == Type::Release) {
      // Отчёт для Telegram («нашла новую версию») — до паузы: после неё перезагрузка
      if (s_report[0]) maybeBoardPoll();
      for (int t : {LOCAL, REMOTE}) s_session->drop(t);
      s_released = true;
      continue;
    }
    if (q.type != Type::EndDialog && stale(q.gen)) continue;
    s_active = true;
    process(q);
    s_active = false;
  }
}

}  // namespace

Backend::Quiet::Quiet(uint32_t waitMs) {
  s_quiet++;
  s_released = false;
  static Request q;  // большая структура — не на стеке задачи; содержимое всегда одно
  q.type = Type::Release;
  // Очередь занята — человек уже просит что-то ещё, ему и уступаем
  if (xQueueSend(s_requests, &q, 0) != pdTRUE) return;
  const uint32_t t0 = millis();
  while (!s_released && millis() - t0 < waitMs) vTaskDelay(pdMS_TO_TICKS(10));
}

Backend::Quiet::~Quiet() { s_quiet--; }

namespace {
bool submit(Type type, const char *body) {
  if (!Backend::ready()) return false;
  static Request q;  // вызывается только из loop()
  q.type = type;
  // Новый запрос отменяет предыдущий; проверка связи (`server`) и конец
  // разговора — нет
  q.gen = type == Type::Health || type == Type::EndDialog ? s_gen.load() : ++s_gen;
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
  s_session = new Session();
  // Подключились к Wi-Fi, возможно к другому: дом стоит попробовать сразу
  WiFi.onEvent([](arduino_event_id_t, arduino_event_info_t) {
    s_localRetries = 0;
    s_localRetryAt = millis();
  }, ARDUINO_EVENT_WIFI_STA_GOT_IP);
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

int Backend::targets(String base[2], String &key) {
  const Endpoints e = snapshot();
  int t[2], n;
  order(e, t, n);
  for (int i = 0; i < n; i++) base[i] = e.base[t[i]];
  key = e.key;
  return n;
}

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

bool Backend::saveVoice(const char *text, const char *path) {
  if (!ready() || s_saveState != (uint8_t)SaveState::None) return false;
  strlcpy(s_save.body, jsonText("text", text).c_str(), sizeof(s_save.body));
  strlcpy(s_save.path, path, sizeof(s_save.path));
  s_saveState = (uint8_t)SaveState::Running;
  s_saveWaiting = true;
  return true;
}

Backend::SaveState Backend::voiceSaved() {
  const auto st = (SaveState)s_saveState.load();
  if (st == SaveState::Done || st == SaveState::Failed) s_saveState = (uint8_t)SaveState::None;
  return st;
}

bool Backend::endDialog() { return submit(Type::EndDialog, nullptr); }

void Backend::cancel() { s_gen++; }
bool Backend::busy() { return s_active.load() || uxQueueMessagesWaiting(s_requests) > 0; }
uint32_t Backend::generation() { return s_gen.load(); }

Backend::PhraseInfo Backend::phrase() {
  PhraseInfo p;
  p.gen = s_capGen.load();
  p.state = (PhraseState)s_capState.load();
  p.durMs = s_capDurMs.load();
  p.endMs = s_capEndMs.load();
  p.speechFrom = s_capFrom.load();
  p.speechTo = s_capTo.load();
  p.hasShort = s_hasShort.load();
  p.shortFrom = s_shortFrom.load();
  p.shortTo = s_shortTo.load();
  return p;
}

void Backend::decide(uint32_t gen, bool send) {
  s_decSend = send ? 1 : 0;
  s_decGen = gen;
}

void Backend::freeAudio(Result &r) {
  free(r.pcm);
  r.pcm = nullptr;
  if (r.stream) r.stream->drop();
  r.stream = nullptr;
}

bool Backend::takeHome(float &lat, float &lon) {
  if (!s_homeNew.exchange(false)) return false;
  lat = s_homeLat;
  lon = s_homeLon;
  return true;
}

bool Backend::poll(Result &out) { return s_results && xQueueReceive(s_results, &out, 0) == pdTRUE; }

void Backend::report(const char *text) {
  xSemaphoreTake(s_addrMutex, portMAX_DELAY);
  strlcpy(s_report, text, sizeof(s_report));
  xSemaphoreGive(s_addrMutex);
  s_boardNow = true;
}

bool Backend::takeUpdateCommand() { return s_cmdUpdate.exchange(false); }

void Backend::printStatus() {
  if (WiFi.status() != WL_CONNECTED) {
    Console::printf("[SRV] нет Wi-Fi\n");
    return;
  }
  if (!submit(Type::Health, nullptr)) Console::printf("[SRV] сервер не задан: server <IP MiniPC> и/или server remote https://…\n");
}
