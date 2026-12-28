#include "ota.h"

#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <NetworkClientSecure.h>
#include <Preferences.h>
#include <Update.h>
#include <WiFi.h>

#include <atomic>

#include "alarms.h"
#include "assistant.h"
#include "audio_out.h"
#include "config.h"
#include "esp_ota_ops.h"
#include "log.h"
#include "mbedtls/pk.h"
#include "mbedtls/sha256.h"
#include "ota_key.h"
#include "server_link.h"
#include "setup_portal.h"
#include "version.h"
#include "wall_clock.h"

#ifndef SFERA_ENV
#define SFERA_ENV "uart"
#endif

// Ядро Arduino по умолчанию сразу признаёт новую прошивку рабочей. Решаем
// сами в Ota::update — после того как она поработает с Wi-Fi.
extern "C" bool verifyRollbackLater() { return true; }

namespace {

using Ota::Source;

enum class Phase : uint8_t { Idle, Checking, Found, Installing, Reboot };
enum class Outcome : uint8_t { None, CheckFailed, UpToDate, Found, InstallFailed, Installed };

struct Release {
  char tag[24];
  char bin[256];  // ссылки на файлы релиза (GitHub переадресует на свой CDN)
  char sig[256];
  uint32_t size;
};

constexpr const char *kBinName = "sfera-" SFERA_ENV ".bin";
constexpr const char *kSigName = "sfera-" SFERA_ENV ".bin.sig";
constexpr const char *kLatestUrl = "https://api.github.com/repos/" OTA_REPO "/releases/latest";

std::atomic<Phase> s_phase{Phase::Idle};
std::atomic<Outcome> s_outcome{Outcome::None};
Source s_src = Source::Auto;
bool s_install = true;
Release s_rel;
char s_error[96] = "";
char s_lastResult[128] = "ещё не проверялось";

Preferences s_prefs;
bool s_pending = false;    // новая прошивка ещё не признана рабочей
bool s_quiet = false;      // перезагрузка после ночного обновления
bool s_sayDone = false;    // сказать «обновление установлено»
bool s_bootChecked = false;
int s_nightDay = -1;       // день года последней ночной проверки
uint32_t s_foundAt = 0;
uint32_t s_rebootAt = 0;

// --- Версии ---

const char *bare(const char *tag) { return (*tag == 'v' || *tag == 'V') ? tag + 1 : tag; }

int compareVersions(const char *a, const char *b) {
  int x[3] = {0}, y[3] = {0};
  if (sscanf(bare(a), "%d.%d.%d", &x[0], &x[1], &x[2]) < 1) return 0;
  if (sscanf(bare(b), "%d.%d.%d", &y[0], &y[1], &y[2]) < 1) return 0;
  for (int i = 0; i < 3; i++) {
    if (x[i] != y[i]) return x[i] < y[i] ? -1 : 1;
  }
  return 0;
}

void setError(const char *fmt, ...) {
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(s_error, sizeof(s_error), fmt, ap);
  va_end(ap);
}

// Корневые сертификаты GitHub и его CDN — из встроенного набора ESP-IDF:
// переживёт смену сертификатов на стороне GitHub
void prepare(NetworkClientSecure &client) {
  client.useBuiltinCACertBundle();
  client.setHandshakeTimeout(20);
}

int get(HTTPClient &http, NetworkClientSecure &client, const char *url, bool api = false) {
  http.setFollowRedirects(HTTPC_FORCE_FOLLOW_REDIRECTS);
  http.setRedirectLimit(5);
  http.setConnectTimeout(15000);
  http.setTimeout(20000);
  http.useHTTP10(true);  // без chunked: тело читаем потоком как есть
  if (!http.begin(client, url)) return HTTPC_ERROR_CONNECTION_REFUSED;
  http.setUserAgent("SFERA/" SFERA_VERSION_NUM);
  if (api) http.addHeader("Accept", "application/vnd.github+json");
  return http.GET();
}

// --- Проверка ---

// Тело ответа в PSRAM: ровно size байт, а если размер не известен (-1) — до
// закрытия соединения. nullptr — оборвалось (15 с без данных) или больше 64 КБ.
char *readBody(NetworkClient *s, int size, size_t &len) {
  constexpr size_t kMax = 64 * 1024;
  if (!s || size == 0 || size > (int)kMax) return nullptr;
  const size_t cap = size > 0 ? (size_t)size : kMax;
  char *buf = static_cast<char *>(ps_malloc(cap));
  if (!buf) return nullptr;
  len = 0;
  uint32_t last = millis();
  while (len < cap) {
    const int n = s->read(reinterpret_cast<uint8_t *>(buf) + len, cap - len);
    if (n > 0) {
      len += n;
      last = millis();
    } else if (size < 0 && !s->connected()) {
      break;  // без Content-Length конец ответа — закрытое соединение
    } else if (millis() - last > 15000) {
      free(buf);
      return nullptr;
    } else {
      delay(5);
    }
  }
  if (size > 0 && len != (size_t)size) {
    free(buf);
    return nullptr;
  }
  return buf;
}

bool fetchLatest() {
  NetworkClientSecure client;
  prepare(client);
  HTTPClient http;
  const int code = get(http, client, kLatestUrl, true);
  if (code == 404) {
    setError("на GitHub ещё нет релизов");
    return false;
  }
  if (code != 200) {
    setError("GitHub: %s", code < 0 ? HTTPClient::errorToString(code).c_str() : String(code).c_str());
    return false;
  }

  // Ответ сначала целиком в память, потом разбор. Разбор прямо из потока
  // обрывался с IncompleteInput: в ответе есть заметки к выпуску (~18 КБ с
  // v0.0.6), и пауза между TLS-пакетами дольше секунды (таймаут потока)
  // выглядела для ArduinoJson концом ответа.
  size_t len = 0;
  char *body = readBody(http.getStreamPtr(), http.getSize(), len);
  http.end();
  if (!body) {
    setError("ответ GitHub оборвался или слишком большой");
    return false;
  }

  JsonDocument filter;
  filter["tag_name"] = true;
  filter["assets"][0]["name"] = true;
  filter["assets"][0]["browser_download_url"] = true;
  filter["assets"][0]["size"] = true;
  JsonDocument doc;
  const DeserializationError err = deserializeJson(doc, body, len, DeserializationOption::Filter(filter));
  free(body);
  if (err) {
    setError("ответ GitHub не разобран: %s", err.c_str());
    return false;
  }

  memset(&s_rel, 0, sizeof(s_rel));
  strlcpy(s_rel.tag, doc["tag_name"] | "", sizeof(s_rel.tag));
  for (JsonObject a : doc["assets"].as<JsonArray>()) {
    const char *name = a["name"] | "";
    if (!strcmp(name, kBinName)) {
      strlcpy(s_rel.bin, a["browser_download_url"] | "", sizeof(s_rel.bin));
      s_rel.size = a["size"] | 0;
    } else if (!strcmp(name, kSigName)) {
      strlcpy(s_rel.sig, a["browser_download_url"] | "", sizeof(s_rel.sig));
    }
  }
  if (!s_rel.tag[0]) {
    setError("у релиза нет тега");
    return false;
  }
  return true;
}

void checkTask(void *) {
  bool ok;
  {  // vTaskDelete деструкторов не вызывает — закрыть до него
    Backend::Quiet quiet(QUIET_WAIT_OTA_MS);  // память — для своего TLS-соединения
    ok = fetchLatest();
  }
  if (!ok) {
    s_outcome = Outcome::CheckFailed;
  } else if (compareVersions(s_rel.tag, SFERA_VERSION_NUM) <= 0) {
    s_outcome = Outcome::UpToDate;
  } else if (!s_rel.bin[0] || !s_rel.sig[0]) {
    setError("в релизе %s нет %s или подписи", s_rel.tag, kBinName);
    s_outcome = Outcome::CheckFailed;
  } else {
    s_outcome = Outcome::Found;
  }
  vTaskDelete(nullptr);
}

// --- Установка ---

bool readExactly(NetworkClient *s, uint8_t *buf, size_t len, uint32_t timeoutMs) {
  size_t got = 0;
  uint32_t last = millis();
  while (got < len) {
    const int n = s->read(buf + got, len - got);
    if (n > 0) {
      got += n;
      last = millis();
    } else if (millis() - last > timeoutMs) {
      return false;
    } else {
      delay(5);
    }
  }
  return true;
}

bool signatureOk(const uint8_t *hash, const uint8_t *sig, size_t sigLen) {
  mbedtls_pk_context pk;
  mbedtls_pk_init(&pk);
  // Для PEM длина включает завершающий ноль
  int rc = mbedtls_pk_parse_public_key(&pk, reinterpret_cast<const unsigned char *>(kOtaPublicKey),
                                       sizeof(kOtaPublicKey));
  if (rc == 0) rc = mbedtls_pk_verify(&pk, MBEDTLS_MD_SHA256, hash, 32, sig, sigLen);
  mbedtls_pk_free(&pk);
  return rc == 0;
}

bool downloadSignature(uint8_t *sig, size_t cap, size_t &len) {
  NetworkClientSecure client;
  prepare(client);
  HTTPClient http;
  const int code = get(http, client, s_rel.sig);
  if (code != 200) {
    setError("подпись не скачалась: %s", code < 0 ? HTTPClient::errorToString(code).c_str() : String(code).c_str());
    return false;
  }
  const int size = http.getSize();
  if (size <= 0 || (size_t)size > cap) {
    setError("странный размер подписи: %d", size);
    return false;
  }
  if (!readExactly(http.getStreamPtr(), sig, size, 15000)) {
    setError("подпись не дочиталась");
    return false;
  }
  len = size;
  return true;
}

bool downloadFirmware(const uint8_t *sig, size_t sigLen) {
  NetworkClientSecure client;
  prepare(client);
  HTTPClient http;
  const int code = get(http, client, s_rel.bin);
  if (code != 200) {
    setError("прошивка не скачалась: %s", code < 0 ? HTTPClient::errorToString(code).c_str() : String(code).c_str());
    return false;
  }
  const int total = http.getSize();
  if (total <= 0 || (s_rel.size && (uint32_t)total != s_rel.size)) {
    setError("размер прошивки %d, в релизе %lu", total, (unsigned long)s_rel.size);
    return false;
  }
  if (!Update.begin(total, U_FLASH)) {
    setError("нет места под прошивку: %s", Update.errorString());
    return false;
  }

  const size_t kBuf = 4096;
  auto *buf = static_cast<uint8_t *>(malloc(kBuf));
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0);

  NetworkClient *stream = http.getStreamPtr();
  size_t done = 0;
  int lastTenth = -1;
  uint32_t lastData = millis();
  bool ok = buf != nullptr;
  if (!ok) setError("нет памяти");
  while (ok && done < (size_t)total) {
    const int n = stream->read(buf, min(kBuf, (size_t)total - done));
    if (n <= 0) {
      if (millis() - lastData > 20000) {
        setError("связь пропала на %u%%", (unsigned)(done * 100 / total));
        ok = false;
      }
      delay(5);
      continue;
    }
    lastData = millis();
    mbedtls_sha256_update(&sha, buf, n);
    if (Update.write(buf, n) != (size_t)n) {
      setError("ошибка записи: %s", Update.errorString());
      ok = false;
      break;
    }
    done += n;
    const int tenth = done * 10 / total;
    if (tenth != lastTenth) {
      lastTenth = tenth;
      Console::printf("[OTA] скачано %d%%\n", tenth * 10);
    }
  }
  http.end();

  uint8_t hash[32];
  mbedtls_sha256_finish(&sha, hash);
  mbedtls_sha256_free(&sha);
  free(buf);

  if (ok && !signatureOk(hash, sig, sigLen)) {
    setError("подпись не сходится — прошивка не установлена");
    ok = false;
  }
  if (!ok) {
    Update.abort();
    return false;
  }
  // Раздел станет загрузочным только сейчас, после проверки подписи
  if (!Update.end()) {
    setError("прошивка не принята: %s", Update.errorString());
    return false;
  }
  return true;
}

void installTask(void *) {
  uint8_t sig[160];
  size_t sigLen = 0;
  const uint32_t t0 = millis();
  Console::printf("[OTA] скачиваю %s %s (%lu КБ)\n", kBinName, s_rel.tag, (unsigned long)(s_rel.size / 1024));
  bool ok;
  {
    Backend::Quiet quiet(QUIET_WAIT_OTA_MS);
    ok = downloadSignature(sig, sizeof(sig), sigLen) && downloadFirmware(sig, sigLen);
  }
  if (ok) {
    Console::printf("[OTA] подпись верна, прошивка записана за %lu с\n", (unsigned long)((millis() - t0) / 1000));
    s_outcome = Outcome::Installed;
  } else {
    s_outcome = Outcome::InstallFailed;
  }
  vTaskDelete(nullptr);
}

// --- Когда можно ---

bool idle() {
  return !Alarms::ringing() && Alarms::timerLeft() < 0 && !strcmp(Assistant::stateName(), "WAIT_WAKE") &&
         !AudioOut::isBusy() && !Backend::busy() && !Portal::active();
}

bool readyToInstall(uint32_t now) {
  if (Alarms::ringing() || Alarms::timerLeft() >= 0) return false;  // после перезагрузки таймер ждал бы время из сети
  switch (s_src) {
    case Source::Serial:
      return true;
    case Source::Voice:
    case Source::Telegram:
      // Сначала договорить «нашла новую версию»
      return now - s_foundAt > 1500 && ((!Backend::busy() && !AudioOut::isBusy()) || now - s_foundAt > 30000);
    default:
      return idle();
  }
}

// Результат — тому, кто просил: голосом или сообщением в Telegram
void say(const char *text, const char *chat = nullptr) {
  if (s_src == Source::Voice) Backend::say(text);
  if (s_src == Source::Telegram) Backend::report(chat ? chat : text);
}

bool startTask(TaskFunction_t fn) {
  return xTaskCreatePinnedToCore(fn, "ota", 12288, nullptr, 1, nullptr, 0) == pdPASS;
}

void handleOutcome(Outcome o, uint32_t now) {
  switch (o) {
    case Outcome::CheckFailed:
      snprintf(s_lastResult, sizeof(s_lastResult), "ошибка: %s", s_error);
      Console::printf("[OTA] проверка не удалась: %s\n", s_error);
      {
        char m[320];
        snprintf(m, sizeof(m), "Не получилось проверить обновления: %s", s_error);
        say("Не получилось проверить обновления.", m);
      }
      s_phase = Phase::Idle;
      break;
    case Outcome::UpToDate:
      snprintf(s_lastResult, sizeof(s_lastResult), "последняя версия (на GitHub %s)", s_rel.tag);
      Console::printf("[OTA] обновлений нет: у меня %s, на GitHub %s\n", SFERA_VERSION_NUM, s_rel.tag);
      {
        char m[192];
        snprintf(m, sizeof(m), "Обновлений нет: у меня %s, на GitHub %s.", SFERA_VERSION_NUM, s_rel.tag);
        say("Обновлений нет, у меня последняя версия.", m);
      }
      s_phase = Phase::Idle;
      break;
    case Outcome::Found: {
      snprintf(s_lastResult, sizeof(s_lastResult), "на GitHub новая версия %s", s_rel.tag);
      Console::printf("[OTA] на GitHub версия %s (у меня %s)\n", s_rel.tag, SFERA_VERSION_NUM);
      const String bad = s_prefs.getString("bad", "");
      if (s_src == Source::Auto && bad == bare(s_rel.tag)) {
        Console::printf("[OTA] %s уже не запустилась однажды — сама не ставлю (вручную: ota update)\n", s_rel.tag);
        s_phase = Phase::Idle;
      } else if (!s_install) {
        Console::printf("[OTA] установить: ota update\n");
        s_phase = Phase::Idle;
      } else {
        char m[256];
        snprintf(m, sizeof(m), "Нашла новую версию %s (у меня %s). Обновляюсь, это займёт около минуты.", s_rel.tag,
                 SFERA_VERSION_NUM);
        say("Нашла новую версию. Обновляюсь, это займёт около минуты.", m);
        if (s_src == Source::Auto) Console::printf("[OTA] поставлю, когда колонка будет свободна\n");
        s_foundAt = now;
        s_phase = Phase::Found;
      }
      break;
    }
    case Outcome::InstallFailed:
      snprintf(s_lastResult, sizeof(s_lastResult), "не установилось: %s", s_error);
      Console::printf("[OTA] обновление не удалось: %s\n", s_error);
      {
        char m[320];
        snprintf(m, sizeof(m), "Не получилось обновиться: %s", s_error);
        say("Не получилось обновиться.", m);
      }
      s_phase = Phase::Idle;
      break;
    case Outcome::Installed:
      s_prefs.putString("try", bare(s_rel.tag));
      s_prefs.putBool("quiet", s_src == Source::Auto);
      s_prefs.putBool("say", s_src == Source::Voice);
      Console::printf("[OTA] перезагружаюсь в %s\n", s_rel.tag);
      s_rebootAt = now + 1000;  // дать логу уйти
      s_phase = Phase::Reboot;
      break;
    default:
      break;
  }
}

}  // namespace

void Ota::begin() {
  s_prefs.begin("ota", false);
  const esp_partition_t *running = esp_ota_get_running_partition();
  esp_ota_img_states_t state;
  s_pending = esp_ota_get_state_partition(running, &state) == ESP_OK && state == ESP_OTA_IMG_PENDING_VERIFY;

  const String tried = s_prefs.getString("try", "");
  if (tried.length() && tried != SFERA_VERSION_NUM) {
    if (esp_ota_get_last_invalid_partition()) {
      Console::printf("[OTA] версия %s не запустилась — вернулась к %s\n", tried.c_str(), SFERA_VERSION_NUM);
      s_prefs.putString("bad", tried);
    }
    s_prefs.remove("try");
    s_prefs.remove("say");
  }
  s_quiet = s_prefs.getBool("quiet", false);
  if (s_quiet) s_prefs.remove("quiet");

  Console::printf("[OTA] прошивка %s (%s), раздел %s%s\n", SFERA_VERSION_NUM, SFERA_ENV, running->label,
                  s_pending ? " — новая, проверяется" : "");
}

void Ota::update(uint32_t now) {
  // Новая прошивка проработала достаточно — отката не будет
  if (s_pending) {
    const bool wifi = WiFi.status() == WL_CONNECTED;
    if ((wifi && now >= OTA_VALID_WIFI_MS) || now >= OTA_VALID_ANYWAY_MS) {
      esp_ota_mark_app_valid_cancel_rollback();
      s_pending = false;
      s_prefs.remove("try");
      Console::printf("[OTA] прошивка %s работает — отката не будет\n", SFERA_VERSION_NUM);
      if (s_prefs.getBool("say", false)) {
        s_prefs.remove("say");
        s_sayDone = true;
      }
    }
  }
  if (s_sayDone && Backend::ready() && idle()) {
    s_sayDone = false;
    Backend::say("Обновление установлено.");
  }

  const Outcome o = s_outcome.exchange(Outcome::None);
  if (o != Outcome::None) handleOutcome(o, now);

  if (s_phase == Phase::Found && readyToInstall(now)) {
    s_phase = Phase::Installing;
    if (!startTask(installTask)) {
      setError("не запустилась задача");
      handleOutcome(Outcome::InstallFailed, now);
    }
  }
  if (s_phase == Phase::Reboot && (int32_t)(now - s_rebootAt) >= 0) {
    AudioOut::stop();
    ESP.restart();
  }

  // Автоматические проверки
  if (s_phase != Phase::Idle || s_pending || WiFi.status() != WL_CONNECTED) return;
  if (!s_bootChecked && now >= OTA_BOOT_CHECK_MS) {
    s_bootChecked = true;
    check(Source::Auto);
    return;
  }
  tm t;
  if (WallClock::now(t) && t.tm_hour == OTA_NIGHT_HOUR && t.tm_min >= OTA_NIGHT_MIN && t.tm_yday != s_nightDay) {
    s_nightDay = t.tm_yday;
    check(Source::Auto);
  }
}

bool Ota::check(Source src, bool install) {
  if (s_phase != Phase::Idle) {
    Console::printf("[OTA] уже идёт проверка или обновление\n");
    return false;
  }
  if (s_pending) {
    Console::printf("[OTA] новая прошивка ещё проверяется — обновиться можно чуть позже\n");
    return false;
  }
  if (WiFi.status() != WL_CONNECTED) {
    Console::printf("[OTA] нет Wi-Fi\n");
    return false;
  }
  s_src = src;
  s_install = install;
  s_phase = Phase::Checking;
  if (src != Source::Auto) Console::printf("[OTA] проверяю релизы github.com/%s…\n", OTA_REPO);
  if (!startTask(checkTask)) {
    s_phase = Phase::Idle;
    return false;
  }
  return true;
}

bool Ota::installing() {
  const Phase p = s_phase;
  return p == Phase::Installing || p == Phase::Reboot;
}

bool Ota::quietBoot() { return s_quiet; }

void Ota::printStatus() {
  static const char *const kPhase[] = {"ждёт", "проверяет", "нашла обновление", "скачивает", "перезагружается"};
  const esp_partition_t *running = esp_ota_get_running_partition();
  Console::printf("[OTA] прошивка %s (%s), раздел %s%s\n", SFERA_VERSION_NUM, SFERA_ENV, running->label,
                  s_pending ? " — новая, проверяется" : "");
  Console::printf("[OTA] сейчас: %s; последняя проверка: %s\n", kPhase[(int)s_phase.load()], s_lastResult);
  const String bad = s_prefs.getString("bad", "");
  if (bad.length()) Console::printf("[OTA] не запустилась: %s (сама не ставится)\n", bad.c_str());
  Console::printf("[OTA] проверка: ota check, обновить: ota update\n");
}
