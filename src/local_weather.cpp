#include "local_weather.h"

#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <NetworkClientSecure.h>
#include <WiFi.h>

#include <atomic>

#include "alarms.h"
#include "ca_certs.h"
#include "commands.h"
#include "config.h"
#include "log.h"
#include "server_link.h"
#include "settings.h"
#include "voice.h"
#include "weather_words.h"

namespace {
enum class Step : uint8_t { Idle, Running, Done, Failed };
std::atomic<Step> s_step{Step::Idle};
bool s_tomorrow = false;
uint32_t s_gen = 0;     // разговор, в котором спросили
char s_place[24];       // «широта,долгота» — копия для задачи
char s_ids[160];        // ответ
char s_error[64];

uint32_t s_askedGen = 0;
bool s_askedTomorrow = false;

bool fetch(WeatherData &w) {
  String place(s_place);
  const int comma = place.indexOf(',');
  const String url = "https://api.open-meteo.com/v1/forecast?latitude=" + place.substring(0, comma) +
                     "&longitude=" + place.substring(comma + 1) +
                     "&current=temperature_2m,weather_code"
                     "&hourly=temperature_2m,weather_code,precipitation_probability,precipitation"
                     "&timezone=auto&forecast_days=2";
  NetworkClientSecure client;
  client.setCACert(kServerRootCA);  // тоже Let's Encrypt
  client.setHandshakeTimeout(10);
  HTTPClient http;
  http.setConnectTimeout(8000);
  http.setTimeout(8000);
  http.useHTTP10(true);  // без chunked
  if (!http.begin(client, url)) {
    strlcpy(s_error, "адрес", sizeof(s_error));
    return false;
  }
  const int code = http.GET();
  if (code != 200) {
    snprintf(s_error, sizeof(s_error), "HTTP %d %s", code, code < 0 ? HTTPClient::errorToString(code).c_str() : "");
    http.end();
    return false;
  }
  JsonDocument doc;
  const DeserializationError e = deserializeJson(doc, http.getString());
  http.end();
  if (e) {
    snprintf(s_error, sizeof(s_error), "JSON: %s", e.c_str());
    return false;
  }
  const char *now = doc["current"]["time"] | "";  // 2026-12-27T08:45
  JsonArray t = doc["hourly"]["temperature_2m"], c = doc["hourly"]["weather_code"],
            p = doc["hourly"]["precipitation_probability"], r = doc["hourly"]["precipitation"];
  if (strlen(now) < 13 || doc["current"]["temperature_2m"].isNull() || t.size() < WeatherData::HOURS ||
      c.size() < WeatherData::HOURS || p.size() < WeatherData::HOURS || r.size() < WeatherData::HOURS) {
    strlcpy(s_error, "прогноз неполный", sizeof(s_error));
    return false;
  }
  w.hour = atoi(now + 11);
  w.temp = lroundf(doc["current"]["temperature_2m"].as<float>());
  w.code = doc["current"]["weather_code"] | 0;
  for (int i = 0; i < WeatherData::HOURS; i++) {
    if (t[i].isNull()) {
      strlcpy(s_error, "прогноз неполный", sizeof(s_error));
      return false;
    }
    w.t[i] = lroundf(t[i].as<float>());
    w.wmo[i] = c[i] | 0;
    w.prob[i] = p[i].isNull() ? 100 : p[i].as<int>();
    w.rain[i] = r[i] | 0.0f;
  }
  w.hours = WeatherData::HOURS;
  return true;
}

void task(void *) {
  const uint32_t t0 = millis();
  bool ok;
  {  // всё, что держит память, закрыть до удаления задачи
    static WeatherData w;
    s_error[0] = 0;
    Backend::Quiet quiet(QUIET_WAIT_MS);  // память — для своего TLS-соединения
    ok = fetch(w);
    if (ok && !weatherWords(w, s_tomorrow, s_ids, sizeof(s_ids))) {
      strlcpy(s_error, "ответ не собрался", sizeof(s_error));
      ok = false;
    }
  }
  Console::printf("[WX] прогноз %s за %lu мс, ОЗУ: свободно %lu КБ, минимум было %lu КБ, стек %u\n",
                  ok ? "получен" : "не получен", (unsigned long)(millis() - t0),
                  (unsigned long)(ESP.getFreeHeap() / 1024), (unsigned long)(ESP.getMinFreeHeap() / 1024),
                  (unsigned)uxTaskGetStackHighWaterMark(nullptr));
  s_step = ok ? Step::Done : Step::Failed;
  vTaskDelete(nullptr);
}
}  // namespace

bool LocalWeather::start(bool tomorrow) {
  const String home = Settings::home();
  if (home.isEmpty() || WiFi.status() != WL_CONNECTED || s_step != Step::Idle) return false;
  strlcpy(s_place, home.c_str(), sizeof(s_place));
  s_tomorrow = tomorrow;
  s_gen = Backend::generation();
  s_step = Step::Running;
  if (xTaskCreatePinnedToCore(task, "weather", 12288, nullptr, 1, nullptr, 0) != pdPASS) {
    s_step = Step::Idle;
    return false;
  }
  Console::printf("[WX] сервера нет — спрашиваю погоду %s сама\n", tomorrow ? "на завтра" : "сейчас");
  return true;
}

void LocalWeather::update() {
  const Step st = s_step;
  if (st != Step::Done && st != Step::Failed) return;
  s_step = Step::Idle;
  if (st == Step::Failed) Console::printf("[WX] ошибка: %s\n", s_error);
  // Пока ждали, начался новый разговор или звонок — ответ уже не к месту
  if (s_gen != Backend::generation() || Alarms::ringing()) return;
  if (st == Step::Failed) {
    Commands::sayOffline(true);  // без «могу назвать погоду»: как раз не вышло
    return;
  }
  Console::printf("[WX] %s\n", s_ids);
  Voice::say(s_ids);
}

void LocalWeather::remember(bool tomorrow, uint32_t gen) {
  s_askedTomorrow = tomorrow;
  s_askedGen = gen;
}

bool LocalWeather::recall(uint32_t gen) {
  if (!s_askedGen || s_askedGen != gen) return false;
  s_askedGen = 0;
  return start(s_askedTomorrow);
}

void LocalWeather::setHome(float lat, float lon) {
  if (!(fabsf(lat) <= 90 && fabsf(lon) <= 180)) return;
  char s[24];
  snprintf(s, sizeof(s), "%.2f,%.2f", lat, lon);  // ~1 км — для погоды хватает
  if (Settings::home() == s) return;
  Settings::setHome(s);
  Console::printf("[WX] город для погоды без сервера сохранён\n");
}

void LocalWeather::printStatus() {
  Console::printf("[WX] погода без сервера: %s\n",
                  Settings::home().isEmpty() ? "город ещё не получен от сервера" : "город задан");
}
