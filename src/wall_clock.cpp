#include "wall_clock.h"

#include <WiFi.h>
#include <esp_sntp.h>
#include <sys/time.h>

#include "config.h"
#include "log.h"
#include "settings.h"
#include "setup_portal.h"

namespace {
// Время до 2024 года — часы не установлены (после включения они идут с 1970)
constexpr time_t VALID_AFTER = 1704067200;  // 2024-01-01

bool s_haveCreds = false;
bool s_wasConnected = false;
uint32_t s_lastAttempt = 0;
volatile bool s_synced = false;

// Уже напечатанные причины отключения (wifi_err_reason_t, бит на причину):
// при каждой попытке их не повторяем, сбрасываются после подключения
uint32_t s_shownReasons[8] = {};
volatile uint8_t s_lastReason = 0;

void onSync(struct timeval *) { s_synced = true; }

const char *reasonText(uint8_t r) {
  switch (r) {
    case WIFI_REASON_NO_AP_FOUND:
      return "сеть не найдена: далеко, выключена или только 5 ГГц (ESP32 видит лишь 2,4 ГГц)";
    case WIFI_REASON_MIC_FAILURE:  // ESP32 так сообщает о неверном пароле WPA2
    case WIFI_REASON_AUTH_FAIL:
    case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT:
    case WIFI_REASON_HANDSHAKE_TIMEOUT:
      return "не прошла авторизация: скорее всего, неверный пароль";
    case WIFI_REASON_ASSOC_FAIL:
    case WIFI_REASON_CONNECTION_FAIL:
      return "точка доступа отказала в подключении";
    case WIFI_REASON_BEACON_TIMEOUT:
      return "пропал сигнал сети";
    default:
      return "см. wifi_err_reason_t в ESP-IDF";
  }
}

void onDisconnected(arduino_event_id_t, arduino_event_info_t info) {
  const uint8_t r = info.wifi_sta_disconnected.reason;
  s_lastReason = r;
  if (!(s_shownReasons[r >> 5] & (1u << (r & 31)))) {
    s_shownReasons[r >> 5] |= 1u << (r & 31);
    Console::printf("[NET] не подключилась (%u): %s\n", r, reasonText(r));
  }
}

void applyTimezone() {
  setenv("TZ", Settings::timezone().c_str(), 1);
  tzset();
}

void connect() {
  const String ssid = Settings::wifiSsid();
  s_haveCreds = !ssid.isEmpty();
  if (!s_haveCreds) {
    if (!Portal::active()) {  // точку доступа для настройки не выключаем
      WiFi.disconnect(true);
      WiFi.mode(WIFI_OFF);
    }
    return;
  }
  WiFi.mode(Portal::active() ? WIFI_AP_STA : WIFI_STA);
  WiFi.setHostname("sfera");
  // Пока открыта точка доступа, без автопереподключения: поиск своей сети
  // перебирает каналы, и телефон теряет связь со страницей настройки
  WiFi.setAutoReconnect(!Portal::active());
  // Без энергосбережения радио: с ним (по умолчанию) каждый пакет ждёт
  // пробуждения модема — задержка 0,5–0,8 с на запрос и загрузка ответа
  // сервера 20–50 КБ/с. Колонка питается от сети, экономить незачем.
  WiFi.setSleep(false);
  // Прервать незаконченную попытку: иначе begin() падает с ошибкой
  // «sta is connecting, cannot set config»
  WiFi.disconnect(false, false);
  WiFi.begin(ssid.c_str(), Settings::wifiPass().c_str());
  // SNTP запускаем после WiFi.mode: до инициализации сетевого стека lwIP
  // configTzTime падает. Дальше SNTP сам повторяет запросы.
  static bool sntpStarted = false;
  if (!sntpStarted) {
    sntpStarted = true;
    configTzTime(Settings::timezone().c_str(), NTP_SERVER_1, NTP_SERVER_2);
  }
  s_lastAttempt = millis();
  Console::printf("[NET] подключаюсь к Wi-Fi «%s»…\n", ssid.c_str());
}
}  // namespace

void WallClock::begin() {
  applyTimezone();
  sntp_set_time_sync_notification_cb(onSync);
  WiFi.onEvent(onDisconnected, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
  connect();
  if (!s_haveCreds) Console::printf("[NET] Wi-Fi не настроен: введите wifi <сеть> <пароль>\n");
}

void WallClock::update(uint32_t now) {
  static bool reportedSync = false;
  if (s_synced && !reportedSync) {
    reportedSync = true;
    tm t;
    if (WallClock::now(t)) {
      Console::printf("[NET] время по NTP: %04d-%02d-%02d %02d:%02d:%02d\n", t.tm_year + 1900, t.tm_mon + 1,
                      t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec);
    }
  }

  if (!s_haveCreds) return;
  const bool connected = WiFi.status() == WL_CONNECTED;
  if (connected != s_wasConnected) {
    s_wasConnected = connected;
    if (connected) {
      memset(s_shownReasons, 0, sizeof(s_shownReasons));
      Console::printf("[NET] Wi-Fi подключён, IP %s, сигнал %d дБм\n", WiFi.localIP().toString().c_str(),
                      WiFi.RSSI());
    } else {
      Console::printf("[NET] Wi-Fi отключился\n");
    }
  }
  // Автопереподключение ESP-IDF иногда сдаётся (сеть долго недоступна):
  // начинаем заново раз в WIFI_RETRY_MS
  // Пока к точке доступа кто-то подключён, не мешаем ему повторными попытками
  if (!connected && now - s_lastAttempt > WIFI_RETRY_MS && !(Portal::active() && WiFi.softAPgetStationNum() > 0))
    connect();
}

bool WallClock::now(tm &t) {
  const time_t ts = time(nullptr);
  if (ts < VALID_AFTER) return false;
  localtime_r(&ts, &t);
  return true;
}

void WallClock::scan() {
  Console::printf("[NET] ищу сети 2,4 ГГц…\n");
  if (WiFi.getMode() == WIFI_OFF) WiFi.mode(WIFI_STA);
  // Во время попытки подключения сканирование не работает: прерываем её,
  // после списка подключение начнётся заново
  WiFi.disconnect(false, false);
  delay(100);
  const int n = WiFi.scanNetworks();
  if (s_haveCreds) connect();
  if (n < 0) {
    Console::printf("[NET] сканирование не удалось (%d)\n", n);
    return;
  }
  if (n == 0) {
    Console::printf("[NET] сетей 2,4 ГГц не найдено\n");
    return;
  }
  for (int i = 0; i < n; i++) {
    Console::printf("  %-32s канал %2ld  %4ld дБм%s\n", WiFi.SSID(i).c_str(), (long)WiFi.channel(i),
                    (long)WiFi.RSSI(i), WiFi.encryptionType(i) == WIFI_AUTH_OPEN ? "  открытая" : "");
  }
  WiFi.scanDelete();
}

void WallClock::setWifi(const String &ssid, const String &pass) {
  memset(s_shownReasons, 0, sizeof(s_shownReasons));
  Settings::setWifi(ssid, pass);
  WiFi.disconnect(true);
  s_wasConnected = false;
  if (ssid.isEmpty()) Console::printf("[NET] сеть забыта, Wi-Fi выключен\n");
  connect();
}

void WallClock::setTimezone(const String &posixTz) {
  Settings::setTimezone(posixTz);
  applyTimezone();
  Console::printf("[NET] часовой пояс %s\n", posixTz.c_str());
}

bool WallClock::setManual(int year, int mon, int day, int hour, int min) {
  tm t = {};
  t.tm_year = year - 1900;
  t.tm_mon = mon - 1;
  t.tm_mday = day;
  t.tm_hour = hour;
  t.tm_min = min;
  t.tm_isdst = -1;
  const time_t ts = mktime(&t);  // местное время по TZ
  if (ts < VALID_AFTER) return false;
  timeval tv = {ts, 0};
  settimeofday(&tv, nullptr);
  return true;
}

const char *WallClock::lastError() {
  if (WiFi.status() == WL_CONNECTED) return "";
  if (!s_lastReason) return "подключаюсь";
  return reasonText(s_lastReason);
}

void WallClock::printStatus() {
  tm t;
  if (now(t)) {
    Console::printf("Время:  %04d-%02d-%02d %02d:%02d:%02d (%s)\n", t.tm_year + 1900, t.tm_mon + 1, t.tm_mday,
                    t.tm_hour, t.tm_min, t.tm_sec, s_synced ? "NTP" : "вручную");
  } else {
    Console::printf("Время:  неизвестно\n");
  }
  Console::printf("Пояс:   %s\n", Settings::timezone().c_str());
  if (!s_haveCreds) {
    Console::printf("Wi-Fi:  не настроен (wifi <сеть> <пароль>)\n");
  } else if (WiFi.status() == WL_CONNECTED) {
    Console::printf("Wi-Fi:  «%s», IP %s, %d дБм\n", WiFi.SSID().c_str(), WiFi.localIP().toString().c_str(),
                    WiFi.RSSI());
  } else {
    // Длина пароля (не сам пароль): у WPA2 он от 8 символов, короче — значит,
    // при вводе что-то потерялось
    Console::printf("Wi-Fi:  «%s», нет подключения (пароль %u симв.)\n", Settings::wifiSsid().c_str(),
                    (unsigned)Settings::wifiPass().length());
  }
}
