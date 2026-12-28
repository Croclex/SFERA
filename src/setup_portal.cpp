#include "setup_portal.h"

#include <DNSServer.h>
#include <ESPmDNS.h>
#include <WebServer.h>
#include <WiFi.h>

#include "audio_out.h"
#include "config.h"
#include "led.h"
#include "log.h"
#include "server_link.h"
#include "settings.h"
#include "voice.h"
#include "wall_clock.h"

namespace {

WebServer *s_web = nullptr;
DNSServer *s_dns = nullptr;
bool s_active = false;
bool s_manual = false;        // включена командой, а не из-за отсутствия сети
uint32_t s_lastActivity = 0;  // последнее обращение к странице
uint32_t s_offlineSince = 0;  // с какого момента нет Wi-Fi (0 — есть)
uint32_t s_savedAt = 0;       // когда сохранили новую сеть (0 — не сохраняли)
uint32_t s_stopAt = 0;        // выключить точку доступа в этот момент (0 — нет)
String s_savedSsid;
char s_pass[SETUP_AP_PASS_LEN + 1] = "";  // пароль точки доступа, новый при каждом start()
bool s_dictating = false;                 // звучит пароль или адрес страницы
uint32_t s_joinedAt = 0;  // когда телефон подключился к точке доступа (0 — не подключён)
bool s_seen = false;      // страницу настройки открыли
bool s_hinted = false;    // адрес уже подсказали
uint32_t s_hintAt = 0;    // когда диктовали последний раз (0 — ещё нет)
NetworkServer s_homeWeb(80);  // домашняя сеть: ответ — только переадресация
bool s_homeOn = false;
Led::Mode s_prevLed = Led::Mode::Idle;

String esc(const String &s) {
  String o;
  o.reserve(s.length() + 8);
  for (char c : s) {
    switch (c) {
      case '&': o += "&amp;"; break;
      case '<': o += "&lt;"; break;
      case '>': o += "&gt;"; break;
      case '"': o += "&quot;"; break;
      default: o += c;
    }
  }
  return o;
}

String jsonEsc(const String &s) {
  String o;
  for (char c : s) {
    if (c == '"' || c == '\\') o += '\\';
    if ((uint8_t)c >= 0x20) o += c;
  }
  return o;
}

const char kHead[] PROGMEM = R"(<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Сфера — настройка</title>
<style>body{font-family:system-ui,sans-serif;margin:0;padding:16px;background:#f4f2fb;color:#222}
main{max-width:420px;margin:auto}h1{font-size:1.4em;margin:.2em 0 .6em}
.card{background:#fff;border-radius:14px;padding:16px;margin-bottom:14px;box-shadow:0 1px 4px #0001}
label{display:block;margin:.7em 0 .25em;font-weight:600}small{color:#666}
input,select{width:100%;box-sizing:border-box;padding:10px;font-size:1em;border:1px solid #ccc;border-radius:9px}
button{width:100%;padding:12px;font-size:1.05em;border:0;border-radius:10px;background:#6a3df0;color:#fff;margin-top:14px}
details{margin-top:1em}summary{color:#6a3df0;cursor:pointer}
.ok{color:#18794e}.bad{color:#b42318}a{color:#6a3df0}</style></head><body><main>)";

const char kTail[] PROGMEM = "</main></body></html>";

void sendPage(const String &body) {
  String page = FPSTR(kHead);
  page += body;
  page += FPSTR(kTail);
  s_web->sendHeader("Cache-Control", "no-store");
  s_web->send(200, "text/html; charset=utf-8", page);
}

String statusLine() {
  if (WiFi.status() == WL_CONNECTED) {
    return "<p class=ok>Подключена к «" + esc(WiFi.SSID()) + "», IP " + WiFi.localIP().toString() + "</p>";
  }
  const String ssid = Settings::wifiSsid();
  if (ssid.isEmpty()) return "<p class=bad>Wi-Fi не настроен</p>";
  return "<p class=bad>Не подключена к «" + esc(ssid) + "»: " + esc(WallClock::lastError()) + "</p>";
}

// Страница — только для подключённых к точке доступа. WebServer слушает и
// домашнюю сеть, а там пароль точки никто не спросит: оттуда — на сервер
bool fromAp() {
  if (s_web->client().localIP() == IPAddress(192, 168, 4, 1)) return true;
  const String home = Backend::address();
  if (home.length()) {
    s_web->sendHeader("Location", home + "/settings", true);
    s_web->send(302, "text/plain", "");
  } else {
    s_web->send(403, "text/plain; charset=utf-8", "Откройте страницу через сеть " SETUP_AP_SSID);
  }
  return false;
}

// «Пароль от сети…», цифры по четыре, «Повторяю», ещё раз — под запись, с паузами.
// intro — фрагмент, который звучит сначала. Очередь звука — 48 мест, здесь 35
void speakPassword(const char *intro) {
  if (!Voice::has("n0")) {  // прошивка новее фрагментов: нужен uploadfs
    Console::printf("[SETUP] нет голосовых цифр (pio run -t uploadfs) — пароль только здесь\n");
    AudioOut::playError();
    return;
  }
  s_dictating = true;
  s_hintAt = millis();
  if (intro) Voice::say(intro);
  Voice::say("setup_pass");
  for (int k = 0; k < 2; k++) {
    AudioOut::tone(0, SETUP_DIGIT_PAUSE_MS);
    if (k) {
      Voice::say("setup_again");
      AudioOut::tone(0, SETUP_DIGIT_PAUSE_MS);
    }
    for (int i = 0; i < SETUP_AP_PASS_LEN; i++) {
      if (i) AudioOut::tone(0, i % 4 ? SETUP_DIGIT_PAUSE_MS : SETUP_GROUP_PAUSE_MS);
      const char id[] = {'n', s_pass[i], 0};
      Voice::say(id);
    }
  }
}

// «Откройте в браузере адрес сфера точка локал»
void speakAddress() {
  s_hinted = true;
  Console::printf("[SETUP] страница не открыта: http://" MDNS_NAME ".local или http://192.168.4.1\n");
  if (!Voice::has("setup_open")) return;
  s_dictating = true;
  s_hintAt = millis();
  Voice::say("setup_open");
}

// http://sfera.local в домашней сети: отправить на настройки сервера. Запрос не
// разбираем и не ждём, loop() не задерживается
void updateHome(bool on) {
  static NetworkClient client;
  static uint32_t since = 0;
  if (on != s_homeOn) {
    s_homeOn = on;
    client.stop();
    if (on) s_homeWeb.begin();
    else s_homeWeb.end();
  }
  if (!on) return;
  if (!client) {
    client = s_homeWeb.accept();
    since = millis();
    if (!client) return;
  }
  if (!client.available()) {
    if (!client.connected() || millis() - since > 1000) client.stop();
    return;
  }
  uint8_t skip[256];
  for (int i = 0; i < 8 && client.available() > 0; i++) client.read(skip, sizeof(skip));
  const String home = Backend::address();
  String r;
  if (home.length()) {
    r = "HTTP/1.1 302 Found\r\nLocation: " + home + "/settings\r\nContent-Length: 0\r\n";
  } else {
    const String text = "Сфера в сети. Адрес сервера не задан.";
    r = "HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: " + String(text.length()) +
        "\r\n";
    r += "Cache-Control: no-store\r\nConnection: close\r\n\r\n" + text;
    client.print(r);
    client.stop();
    return;
  }
  client.print(r + "Cache-Control: no-store\r\nConnection: close\r\n\r\n");
  client.stop();
}

// Страница открылась на экране (её скрипт): проверочные запросы телефона
// приходят и без человека, по ним судить нельзя
void handleSeen() {
  if (!fromAp()) return;
  s_seen = true;
  s_lastActivity = millis();
  s_web->send(204, "text/plain", "");
}

void handleRoot() {
  if (!fromAp()) return;
  s_lastActivity = millis();
  if (s_web->hasArg("rescan")) WiFi.scanNetworks(true);
  const int n = WiFi.scanComplete();
  const String cur = Settings::wifiSsid();
  String b = "<h1>Сфера — настройка</h1>";
  if (!cur.isEmpty() || WiFi.status() == WL_CONNECTED) b += "<div class=card>" + statusLine() + "</div>";
  b += "<script>fetch('/seen')</script>";
  if (n == WIFI_SCAN_RUNNING) {  // форму — вместе со списком: обновление стёрло бы введённое
    sendPage(b + "<div class=card><p>Ищу сети Wi-Fi…</p></div><meta http-equiv=refresh content=3>");
    return;
  }
  // Список сетей; имя руками — только для скрытой сети или если список пуст
  String options;
  bool listed = false;
  for (int i = 0; i < n; i++) {
    const String s = WiFi.SSID(i);
    bool skip = s.isEmpty();
    for (int k = 0; k < i && !skip; k++) skip = WiFi.SSID(k) == s;  // несколько точек одной сети
    if (skip) continue;
    listed = listed || s == cur;
    options += "<option value=\"" + esc(s) + "\"" + (s == cur ? " selected" : "") + ">" + esc(s) +
               (WiFi.RSSI(i) < -75 ? " (слабый сигнал)" : "") + "</option>";
  }
  const bool typed = options.isEmpty() || (!cur.isEmpty() && !listed);
  b += "<form class=card method=post action=/save onsubmit=\"this.b.disabled=true\">";
  b += "<label>Ваша сеть Wi-Fi <small>(только 2,4 ГГц)</small></label>";
  if (options.length()) {
    b += "<select id=list required onchange=pick()><option value=''>— выберите —</option>" + options +
         "<option value=other" + (typed ? " selected" : "") + ">Другая сеть…</option></select>";
  } else {
    b += "<p><small>Сети не найдены.</small></p>";
  }
  b += "<small><a href=/?rescan=1>Искать снова</a></small>";
  b += String("<div id=box") + (typed ? "" : " hidden") + "><label>Имя сети</label><input id=ssid name=ssid value=\"" +
       esc(cur) + "\" oninput=moved()></div>";
  b += String("<label>Пароль от неё</label><input name=pass type=password autocomplete=off oninput=moved()") +
       (cur.isEmpty() ? ">" : " placeholder=\"пусто — не менять\">");
  b += "<details id=more><summary>Дополнительно: сервер и ключ доступа</summary>";
  if (Backend::hasKey())
    b += "<p><small>Если меняете сеть, её пароль или адрес сервера, введите ключ заново: старый колонка сотрёт.</small></p>";
  b += "<label>Сервер дома <small>(IP MiniPC)</small></label><input name=home value=\"" +
       esc(Backend::address()) + "\" placeholder=\"192.168.1.10\">";
  b += "<label>Сервер через интернет</label><input name=remote value=\"" + esc(Backend::remote()) +
       "\" placeholder=\"https://….ts.net\">";
  b += String("<label>Ключ доступа <small>(") + (Backend::hasKey() ? "задан" : "не задан") +
       ")</small></label><input name=key type=password autocomplete=off placeholder=\"пусто — не менять\"></details>";
  b += "<button name=b>Подключить</button></form>";
  b += "<p><small>Сеть «" SETUP_AP_SSID "» выключится сама, когда колонка подключится к Wi-Fi.</small></p>";
  // moved(): ключ сотрётся — показать, где его ввести
  b += String("<script>const $=i=>document.getElementById(i);function moved(){") +
       (Backend::hasKey() ? "$('more').open=true" : "") +
       "}function pick(){const l=$('list'),o=l.selectedIndex==l.options.length-1;$('box').hidden=!o;"
       "$('ssid').value=o?'':l.value;moved()}</script>";
  sendPage(b);
}

void handleSave() {
  if (!fromAp()) return;
  s_lastActivity = millis();
  String ssid = s_web->arg("ssid");
  ssid.trim();
  if (ssid.isEmpty()) {
    sendPage("<div class=card><p class=bad>Не указано имя сети.</p><a href=/>Назад</a></div>");
    return;
  }
  String pass = s_web->arg("pass");
  // Другая сеть, другой пароль той же сети (двойник с тем же именем) или другой
  // адрес сервера — ключ может уйти чужому серверу
  bool moved = ssid != Settings::wifiSsid() || (pass.length() && pass != Settings::wifiPass());
  // Пароль не введён и сеть та же — оставить сохранённый
  if (pass.isEmpty() && ssid == Settings::wifiSsid()) pass = Settings::wifiPass();
  const String home = s_web->arg("home");
  const String remote = s_web->arg("remote");
  const String key = s_web->arg("key");
  moved = moved || home != Backend::address() || remote != Backend::remote();
  // Стереть до смены адреса: запросы идут в другой задаче
  const bool dropped = moved && Backend::hasKey() && key.isEmpty();
  if (moved) Backend::setKey("");
  if (home != Backend::address()) Backend::setAddress(home);
  if (remote != Backend::remote()) Backend::setRemote(remote);

  Console::printf("[SETUP] сохранено: сеть «%s», сервер дома «%s», через интернет «%s»%s\n", ssid.c_str(),
                  Backend::address().c_str(), Backend::remote().c_str(), key.length() ? ", новый ключ" : dropped ? ", ключ стёрт" : "");
  s_savedSsid = ssid;
  s_savedAt = millis();
  s_stopAt = 0;
  sendPage("<h1>Подключаюсь…</h1><div class=card><p id=st>Подключаюсь к «" + esc(ssid) +
           "»…</p>" +
           (dropped ? "<p class=bad>Ключ доступа стёрт: без него сервер не ответит. Введите его на этой странице.</p>" : "") +
           "</div><script>let n=0;function p(){fetch('/status').then(r=>r.json()).then(j=>{"
           "const e=document.getElementById('st');if(j.connected){e.className='ok';e.innerHTML="
           "'Готово! Колонка подключилась к «'+j.ssid+'», IP '+j.ip+'.<br>Сеть «" SETUP_AP_SSID
           "» сейчас выключится — верните телефон в свою сеть.'}else if(++n>15){e.className='bad';"
           "e.innerHTML='Не подключилась: '+j.error+'. <a href=/>Попробовать снова</a>'}else setTimeout(p,2000)})"
           ".catch(()=>setTimeout(p,2000))}setTimeout(p,3000)</script>");
  // Подключение — после ответа: страница должна успеть уйти
  delay(200);
  WallClock::setWifi(ssid, pass);
  if (key.length()) Backend::setKey(key);  // уже не для прежней сети
}

// Подключена по-настоящему: сразу после сохранения WiFi.status() ещё
// показывает старое соединение, а адреса уже нет
bool online() { return WiFi.status() == WL_CONNECTED && WiFi.localIP() != IPAddress(0, 0, 0, 0); }

void handleStatus() {
  if (!fromAp()) return;
  s_lastActivity = millis();
  const bool ok = online() && millis() - s_savedAt > 1500;
  String j = "{\"connected\":" + String(ok ? "true" : "false") + ",\"ssid\":\"" + jsonEsc(esc(WiFi.SSID())) +
             "\",\"ip\":\"" + (ok ? WiFi.localIP().toString() : String()) + "\",\"error\":\"" +
             jsonEsc(esc(WallClock::lastError())) + "\"}";
  s_web->send(200, "application/json; charset=utf-8", j);
}

// Любой другой адрес — на страницу настройки: так телефон показывает её сам
void handleOther() {
  if (!fromAp()) return;
  s_web->sendHeader("Location", "http://192.168.4.1/", true);
  s_web->send(302, "text/plain", "");
}

}  // namespace

void Portal::begin() { s_lastActivity = millis(); }

bool Portal::active() { return s_active; }

bool Portal::start(const char *reason) {
  if (s_active) return true;
  s_active = true;  // до WiFi.mode: WallClock смотрит на этот флаг
  // AP + STA: колонка продолжает пробовать свою сеть, пока открыта страница
  WiFi.mode(WIFI_AP_STA);
  static bool eventsSet = false;
  if (!eventsSet) {  // для диагностики: видно, доходит ли телефон до точки доступа
    eventsSet = true;
    WiFi.onEvent([](arduino_event_id_t, arduino_event_info_t i) {
      Console::printf("[SETUP] телефон подключился к точке доступа\n");
    }, ARDUINO_EVENT_WIFI_AP_STACONNECTED);
    WiFi.onEvent([](arduino_event_id_t, arduino_event_info_t i) {
      Console::printf("[SETUP] телефон отключился (причина %u)\n", i.wifi_ap_stadisconnected.reason);
    }, ARDUINO_EVENT_WIFI_AP_STADISCONNECTED);
    WiFi.onEvent([](arduino_event_id_t, arduino_event_info_t i) {
      Console::printf("[SETUP] телефону выдан адрес " IPSTR "\n", IP2STR(&i.wifi_ap_staipassigned.ip));
    }, ARDUINO_EVENT_WIFI_AP_STAIPASSIGNED);
  }
  // Канал — как у домашней сети: у ESP32 одно радио, точка доступа и
  // подключение к роутеру работают на одном канале
  const int ch = WiFi.status() == WL_CONNECTED ? WiFi.channel() : 1;
  for (int i = 0; i < SETUP_AP_PASS_LEN; i++) s_pass[i] = '0' + esp_random() % 10;  // Wi-Fi включён — случайность настоящая
  if (!WiFi.softAP(SETUP_AP_SSID, s_pass, ch)) {
    Console::printf("[SETUP] не удалось включить точку доступа\n");
    s_active = false;
    return false;
  }
  WiFi.softAPConfig(IPAddress(192, 168, 4, 1), IPAddress(192, 168, 4, 1), IPAddress(255, 255, 255, 0));
  Console::printf("[SETUP] канал %d, адрес %s\n", ch, WiFi.softAPIP().toString().c_str());
  if (!s_web) {
    s_web = new WebServer(80);
    s_web->on("/", HTTP_GET, handleRoot);
    s_web->on("/save", HTTP_POST, handleSave);
    s_web->on("/status", HTTP_GET, handleStatus);
    s_web->on("/seen", HTTP_GET, handleSeen);
    s_web->onNotFound(handleOther);
  }
  if (!s_dns) s_dns = new DNSServer();
  s_dns->start(53, "*", IPAddress(192, 168, 4, 1));
  updateHome(false);  // порт 80 нужен странице настройки
  s_web->begin();
  WiFi.scanNetworks(true);  // список сетей для страницы — в фоне
  s_manual = strcmp(reason, "по команде") == 0;
  s_lastActivity = millis();
  s_savedAt = s_stopAt = s_joinedAt = 0;
  s_seen = s_hinted = false;
  s_prevLed = Led::Mode::Idle;
  Led::setMode(Led::Mode::Setup);
  Console::printf("[SETUP] точка доступа «%s» (пароль %s) → http://" MDNS_NAME ".local или http://192.168.4.1 — %s\n", SETUP_AP_SSID, s_pass,
                  reason);
  s_hintAt = 0;
  // Настроенный Wi-Fi пропал — молчим: подскажем, когда попросят онлайн-функцию
  if (s_manual) speakPassword(nullptr);
  else if (Settings::wifiSsid().isEmpty()) speakPassword(Voice::has("setup_hello") ? "setup_hello" : "setup_net");
  return true;
}

// Сеть только что сохранили, колонка к ней подключается. Не вышло (неверный
// пароль) — подсказки снова нужны
static bool connecting() { return s_savedAt && millis() - s_savedAt < SETUP_CONNECT_MS; }

static bool speakHint(const char *intro) {
  if (!s_active || s_stopAt || connecting()) return false;
  if (WiFi.softAPgetStationNum() > 0) speakAddress();
  else speakPassword(intro);
  return true;
}

bool Portal::offerSetup() { return speakHint("setup_net"); }

bool Portal::repeatHint() {
  const bool settingUp = s_manual || Settings::wifiSsid().isEmpty() || WiFi.softAPgetStationNum() > 0 ||
                         (s_hintAt && millis() - s_hintAt < SETUP_REPEAT_MS);
  return settingUp && speakHint(nullptr);
}

bool Portal::dictating() { return s_dictating && AudioOut::isBusy(); }

void Portal::stop() {
  if (!s_active) return;
  Console::printf("[SETUP] выключаю точку доступа\n");
  s_web->stop();
  s_dns->stop();
  WiFi.softAPdisconnect(true);
  s_active = false;
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  Led::setMode(s_prevLed);
  Console::printf("[SETUP] точка доступа выключена\n");
}

void Portal::update(uint32_t) {
  // Своё «сейчас»: отметки времени ставятся и внутри loop() (команда `setup`,
  // страница) — с переданным в начале цикла now разность ушла бы в минус
  const uint32_t now = millis();
  if (!AudioOut::isBusy()) s_dictating = false;
  const bool connected = WiFi.status() == WL_CONNECTED;
  if (connected) s_offlineSince = 0;
  else if (!s_offlineSince) s_offlineSince = now ? now : 1;

  // Имя sfera.local — с первого подключения к любой сети
  static bool mdns = false;
  if (!mdns && (s_active || online())) {
    mdns = true;
    if (!MDNS.begin(MDNS_NAME)) Console::printf("[NET] имя " MDNS_NAME ".local не работает: mDNS не запустился\n");
  }

  if (!s_active) {
    updateHome(online());
    // Сеть не настроена — сразу; не подключается — через SETUP_AUTO_AFTER_MS
    const bool noCreds = Settings::wifiSsid().isEmpty();
    if ((noCreds && now > 5000) || (s_offlineSince && now - s_offlineSince > SETUP_AUTO_AFTER_MS)) {
      start(noCreds ? "Wi-Fi не настроен" : "нет подключения к Wi-Fi");
    }
    return;
  }

  s_dns->processNextRequest();
  s_web->handleClient();

  // Сохранили новую сеть и подключились — сообщить и выключить точку доступа
  if (s_savedAt && online() && now - s_savedAt > 1500 && !s_stopAt) {
    Console::printf("[SETUP] подключилась к «%s», IP %s\n", WiFi.SSID().c_str(), WiFi.localIP().toString().c_str());
    Voice::say("setup_ok");
    s_stopAt = now + SETUP_STOP_DELAY_MS;  // страница успеет показать «Готово»
  }
  if (s_stopAt && (int32_t)(now - s_stopAt) >= 0) {
    Console::printf("[SETUP] сеть настроена\n");
    stop();
    return;
  }
  // Подключён телефон — ждём его, сколько нужно
  if (WiFi.softAPgetStationNum() > 0) {
    s_lastActivity = now;
    if (!s_joinedAt) {
      s_joinedAt = now ? now : 1;
      if (dictating()) AudioOut::stop();  // пароль уже введён — дальше не диктуем
    }
    if (!s_seen && !s_hinted && !s_savedAt && now - s_joinedAt > SETUP_HINT_AFTER_MS && !AudioOut::isBusy()) speakAddress();
    return;
  }
  s_joinedAt = 0;
  // Никто не пользуется страницей, а Wi-Fi работает — выключить
  const uint32_t idle = s_manual ? SETUP_MANUAL_IDLE_MS : SETUP_IDLE_MS;
  if (connected && now - s_lastActivity > idle) {
    Console::printf("[SETUP] страницу не открывали %lu с, Wi-Fi работает\n", (unsigned long)(now - s_lastActivity) / 1000);
    stop();
  }
}
