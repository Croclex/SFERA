#include "radio.h"

#include <HTTPClient.h>
#include <NetworkClientSecure.h>

#include <atomic>

#include "audio_out.h"
#include "audio_stream.h"
#include "ca_certs.h"
#include "config.h"
#include "log.h"
#include "mulaw.h"
#include "server_link.h"

namespace {

enum class Want : uint8_t { Off, Play, Pause };

std::atomic<uint8_t> s_want{(uint8_t)Want::Off};
// Номер сеанса: play/stop/pause/resume меняют его, и задача радио бросает
// текущее соединение
std::atomic<uint32_t> s_session{0};
SemaphoreHandle_t s_mutex = nullptr;
char s_path[128] = "";
char s_name[48] = "";
// Станция не ответила: название для «Станция … сейчас не отвечает» (takeDead)
char s_deadName[48] = "";
std::atomic<bool> s_dead{false};
TaskHandle_t s_task = nullptr;

// Для `radio`: что сейчас с потоком
std::atomic<uint32_t> s_rxBytes{0};
std::atomic<uint32_t> s_fillMs{0};
std::atomic<int8_t> s_target{-1};  // 0 — дома, 1 — через интернет

// Соединение — не на стеке задачи (TLS-контекст в несколько КБ)
NetworkClient s_plain;
NetworkClientSecure s_secure;
HTTPClient s_http;

Want want() { return (Want)s_want.load(); }

void setWant(Want w) {
  s_want = (uint8_t)w;
  s_session++;
  if (s_task) xTaskNotifyGive(s_task);
}

bool alive(uint32_t my) { return s_session.load() == my; }

// Пауза, которую прерывает смена сеанса
void sleepAlive(uint32_t ms, uint32_t my) {
  const uint32_t t0 = millis();
  while (alive(my) && millis() - t0 < ms) vTaskDelay(pdMS_TO_TICKS(50));
}

// Длина следующего куска тела chunked (если сервер или прокси всё-таки так
// прислали). -1 — ошибка, 0 — конец тела.
long readChunkSize(NetworkClient *s) {
  char line[20];
  size_t n = 0;
  const uint32_t t0 = millis();
  while (millis() - t0 < 10000) {
    const int c = s->read();
    if (c < 0) {
      if (!s->connected()) return -1;
      vTaskDelay(pdMS_TO_TICKS(2));
      continue;
    }
    if (c == '\r') continue;
    if (c == '\n') {
      if (!n) continue;  // CRLF после прошлого куска
      line[n] = 0;
      return strtol(line, nullptr, 16);
    }
    if (n < sizeof(line) - 1) line[n++] = (char)c;
  }
  return -1;
}

// Подключиться к потоку: адреса — как у запросов (сработавший последним —
// первым). Колонка просит HTTP/1.0: тело идёт без chunked, до закрытия.
enum class Conn : uint8_t { Ok, NoServer, Dead };

Conn connect(const char *path) {
  bool dead = false;
  String base[2], key;
  const int n = Backend::targets(base, key);
  static const char *kHeaders[] = {"Transfer-Encoding"};
  for (int i = 0; i < n; i++) {
    const bool tls = base[i].startsWith("https://");
    NetworkClient &c = tls ? static_cast<NetworkClient &>(s_secure) : s_plain;
    c.stop();
    s_http.setReuse(false);
    s_http.useHTTP10(true);
    s_http.collectHeaders(kHeaders, 1);
    if (!s_http.begin(c, base[i] + path)) continue;
    s_http.setConnectTimeout(tls ? 8000 : 1500);
    s_http.setTimeout(10000);
    if (key.length()) s_http.addHeader("X-Sfera-Key", key);
    const int code = s_http.GET();
    if (code == 200) {
      s_target = tls ? 1 : 0;
      return Conn::Ok;
    }
    // Сервер ответил, но станция не открылась (502) или её нет (404):
    // переподключаться бессмысленно
    if (code == 502 || code == 404) dead = true;
    Console::printf("[RADIO] %s: %s\n", tls ? "через интернет" : "дома",
                    code < 0 ? HTTPClient::errorToString(code).c_str() : (String("HTTP ") + code).c_str());
    s_http.end();
    c.stop();
  }
  return dead ? Conn::Dead : Conn::NoServer;
}

void disconnect() {
  s_http.end();
  s_plain.stop();
  s_secure.stop();
  s_target = -1;
}

// Читает поток в буфер, пока сеанс не сменился, звук не бросили или связь
// не оборвалась. true — бросили (пауза), false — оборвалась.
bool pumpStream(LiveStream *ls, uint32_t my) {
  NetworkClient *s = s_http.getStreamPtr();
  const bool chunked = s_http.header("Transfer-Encoding").equalsIgnoreCase("chunked");
  static uint8_t raw[512];
  static int16_t pcm[512];
  long chunkLeft = 0;
  uint32_t last = millis();
  while (alive(my) && !ls->abandoned.load()) {
    s_fillMs = ls->available() * 1000 / AUDIO_SAMPLE_RATE;
    if (ls->space() < sizeof(raw)) {  // буфер полон: звук ещё не начал играть или играет медленнее
      vTaskDelay(pdMS_TO_TICKS(20));
      last = millis();
      continue;
    }
    size_t want = sizeof(raw);
    if (chunked) {
      if (!chunkLeft) {
        chunkLeft = readChunkSize(s);
        if (chunkLeft <= 0) return false;
      }
      want = min<size_t>(want, chunkLeft);
    }
    const int a = s->available();
    if (a > 0) {
      const int n = s->read(raw, min<size_t>(a, want));
      if (n <= 0) continue;
      if (chunked) chunkLeft -= n;
      for (int k = 0; k < n; k++) pcm[k] = Mulaw::decode(raw[k]);
      ls->write(pcm, n);
      s_rxBytes += n;
      last = millis();
    } else if (!s->connected()) {
      return false;
    } else if (millis() - last > 10000) {
      Console::printf("[RADIO] поток молчит 10 с\n");
      return false;
    } else {
      vTaskDelay(pdMS_TO_TICKS(5));
    }
  }
  return ls->abandoned.load();
}

void runSession(uint32_t my) {
  char path[128], name[48];
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  strlcpy(path, s_path, sizeof(path));
  strlcpy(name, s_name, sizeof(name));
  xSemaphoreGive(s_mutex);

  LiveStream *ls = nullptr;  // свой (писателя) конец потока
  int fails = 0;
  bool giveUp = false, dead = false;
  while (alive(my)) {
    const Conn conn = connect(path);
    if (conn == Conn::Dead) {
      giveUp = dead = true;
      break;
    }
    if (conn != Conn::Ok) {
      if (++fails > RADIO_RECONNECTS) {
        giveUp = true;
        break;
      }
      Console::printf("[RADIO] нет связи с сервером, попытка %d из %d через %d с\n", fails, RADIO_RECONNECTS, fails);
      sleepAlive(fails * 1000, my);
      continue;
    }
    if (!alive(my)) {
      disconnect();
      break;
    }
    Console::printf("[RADIO] «%s» %s\n", name, ls ? "— снова на связи" : (s_target ? "через интернет" : "дома"));
    if (!ls) {
      ls = LiveStream::create((uint32_t)AUDIO_SAMPLE_RATE * RADIO_BUFFER_MS / 1000);
      if (!ls) {
        Console::printf("[RADIO] нет памяти под буфер\n");
        disconnect();
        giveUp = true;
        break;
      }
      AudioOut::playLive(ls);  // при неудаче поток сразу брошен — это видно ниже
    }
    const uint32_t rx0 = s_rxBytes.load();
    const bool abandoned = pumpStream(ls, my);
    const uint32_t got = s_rxBytes.load() - rx0;
    disconnect();
    if (!alive(my)) break;
    if (abandoned) {
      // Звук прервали (wake word, будильник, другой звук) — пауза: Assistant
      // возобновит станцию, когда освободится
      Console::printf("[RADIO] пауза\n");
      uint8_t exp = (uint8_t)Want::Play;
      if (alive(my)) s_want.compare_exchange_strong(exp, (uint8_t)Want::Pause);
      break;
    }
    // Поток оборвался почти сразу (меньше 2 с звука) — это не случайный
    // обрыв, а станция, которая не играет: считать попыткой, а не начинать заново
    if (got < (uint32_t)AUDIO_SAMPLE_RATE * 2) {
      if (++fails > RADIO_RECONNECTS) {
        giveUp = true;
        break;
      }
    } else {
      fails = 1;
    }
    Console::printf("[RADIO] связь оборвалась, переподключаюсь\n");
    sleepAlive(1000, my);
  }
  if (ls) {
    // Сеанс сменился (стоп, пауза, другая станция) — накопленное не доигрывать
    if (!alive(my) || giveUp) ls->cut = true;
    ls->finish();
  }
  s_fillMs = 0;
  if (giveUp && alive(my)) {
    s_want = (uint8_t)Want::Off;
    if (dead) {
      // Сервер доступен, а станция — нет (мёртвая ссылка в каталоге)
      Console::printf("[RADIO] станция «%s» не отвечает — радио выключено\n", name);
      // Сказать голосом — из loop() (Backend не вызывают из других задач)
      xSemaphoreTake(s_mutex, portMAX_DELAY);
      strlcpy(s_deadName, name, sizeof(s_deadName));
      xSemaphoreGive(s_mutex);
      s_dead = true;
    } else {
      Console::printf("[RADIO] не получилось подключиться к потоку — радио выключено\n");
      AudioOut::playError();
    }
  }
}

void radioTask(void *) {
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    while (want() == Want::Play) runSession(s_session.load());
  }
}

}  // namespace

void Radio::begin() {
  s_mutex = xSemaphoreCreateMutex();
  s_secure.setCACert(kServerRootCA);
  s_secure.setHandshakeTimeout(15);
  // 12 КБ: TLS-рукопожатие (mbedTLS) идёт на стеке этой задачи
  xTaskCreatePinnedToCore(radioTask, "radio", 12288, nullptr, 2, &s_task, 0);
}

void Radio::play(const char *path, const char *name) {
  if (!path || !*path) return;
  if (AudioOut::liveOn()) AudioOut::stop();  // другая станция поверх играющей
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  strlcpy(s_path, path, sizeof(s_path));
  strlcpy(s_name, name && *name ? name : path, sizeof(s_name));
  xSemaphoreGive(s_mutex);
  s_rxBytes = 0;
  Console::printf("[RADIO] включаю «%s»\n", s_name);
  setWant(Want::Play);
}

void Radio::stop() {
  if (want() == Want::Off) return;
  // Играющий поток прервать сразу; ждущий в очереди уберёт cut
  if (AudioOut::liveOn()) AudioOut::stop();
  Console::printf("[RADIO] выключено\n");
  setWant(Want::Off);
}

void Radio::pause() {
  if (want() != Want::Play) return;
  setWant(Want::Pause);
  AudioOut::stop();
}

void Radio::resume() {
  if (want() != Want::Pause) return;
  Console::printf("[RADIO] продолжаю «%s»\n", s_name);
  setWant(Want::Play);
}

bool Radio::takeDead(char *name, size_t size) {
  if (!s_dead.exchange(false)) return false;
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  strlcpy(name, s_deadName, size);
  xSemaphoreGive(s_mutex);
  return true;
}

bool Radio::playing() { return want() == Want::Play; }
bool Radio::paused() { return want() == Want::Pause; }

void Radio::printStatus() {
  const Want w = want();
  if (w == Want::Off) {
    Console::printf("[RADIO] выключено. Включается голосом: «Включи радио Маяк»\n");
    return;
  }
  const int8_t t = s_target.load();
  Console::printf("[RADIO] «%s»: %s%s, принято %lu КБ, в буфере %lu мс\n", s_name,
                  w == Want::Pause ? "пауза" : AudioOut::liveOn() ? "играет" : "подключается",
                  t < 0 ? "" : t ? " (через интернет)" : " (дома)", (unsigned long)(s_rxBytes.load() / 1024),
                  (unsigned long)s_fillMs.load());
}
