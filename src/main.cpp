// SFERA — офлайн-умная колонка на ESP32-S3 N16R8
//
//   INMP441 ─I2S0─▶ кольцевой буфер ─▶ Edge Impulse KWS ─▶ события
//                                                           │
//   MAX98357 ×2 ◀─I2S1─ сигналы ◀── конечный автомат ◀──────┘ ──▶ команды
//
// Команды в Serial (monitor 921600): help — список

#include <Arduino.h>

#include "alarms.h"
#include "assistant.h"
#include "audio_in.h"
#include "aec.h"
#include "audio_out.h"
#include "bt_speaker.h"
#include "commands.h"
#include "config.h"
#include "detector.h"
#include "led.h"
#include "local_weather.h"
#include "log.h"
#include "ota.h"
#include "radio.h"
#include "server_link.h"
#include "settings.h"
#include "setup_portal.h"
#include "version.h"
#include "voice.h"
#include "wall_clock.h"

static QueueHandle_t s_events = nullptr;
static uint32_t s_loopMaxGap = 0;  // самая долгая пауза loop(), мс (`led`)

// ---------------------------------------------------------------------------
// Запись звука для датасета: `rec <мс>` → "#WAV <rate> <bytes>\n" + PCM s16le + "\n#END\n"
// Читается скриптом tools/record_dataset.py
// ---------------------------------------------------------------------------
// `kws off`: распознавание выключено, пока пишется датасет (tools/
// replay_record.py, record_dataset.py) — иначе записанное «Привет, Сфера»
// будит колонку, и её ответ попадает в следующие клипы
static bool s_kwsOff = false;

static void recordClip(uint32_t ms) {
  if (ms == 0 || ms > REC_MAX_MS) {
    Console::printf("#ERR длина 1..%d мс\n", REC_MAX_MS);
    return;
  }
  const size_t n = (size_t)AUDIO_SAMPLE_RATE * ms / 1000;
  auto *buf = static_cast<int16_t *>(ps_malloc(n * sizeof(int16_t)));
  if (!buf) {
    Console::printf("#ERR нет памяти\n");
    return;
  }

  Detector::setPaused(true);
  Led::setMode(Led::Mode::Recording);

  uint32_t cursor = AudioIn::position();
  AudioIn::read(cursor, buf, n, ms + 1000);

  Console::beginTransfer();
  Serial.printf("#WAV %d %u\n", AUDIO_SAMPLE_RATE, (unsigned)(n * sizeof(int16_t)));
  Serial.write(reinterpret_cast<const uint8_t *>(buf), n * sizeof(int16_t));
  Serial.print("\n#END\n");
  Console::endTransfer();

  free(buf);
  Detector::setPaused(s_kwsOff);
  Led::setMode(Led::Mode::Idle);
  // Состояние автомата не меняли — восстановим цвет по нему
  if (strcmp(Assistant::stateName(), "LISTENING") == 0) Led::setMode(Led::Mode::Listening);
}

// `cls <байт>` + сырые PCM s16le → классификация клипа моделью (tools/test_model.py)
static void classifyFromSerial(uint32_t bytes) {
  if (bytes == 0 || bytes > 2 * AUDIO_SAMPLE_RATE * 4 || bytes % 2) {
    Console::printf("#CLS ERR размер\n");
    return;
  }
  auto *buf = static_cast<int16_t *>(ps_malloc(bytes));
  if (!buf) {
    Console::printf("#CLS ERR нет памяти\n");
    return;
  }
  // Потоковое распознавание занимает ядро — на время приёма останавливаем его,
  // иначе приёмный буфер USB переполняется
  Detector::setPaused(true);
  Serial.setTimeout(3000);
  const size_t got = Serial.readBytes(reinterpret_cast<uint8_t *>(buf), bytes);
  if (got != bytes) {
    Console::printf("#CLS ERR получено %u из %u\n", (unsigned)got, (unsigned)bytes);
    Detector::setPaused(false);
  } else {
    Detector::classifyClip(buf, bytes / 2);  // снимет паузу сама
  }
  free(buf);
}

static void printInfo() {
  Console::printf("\n========== SFERA ==========\n");
  Console::printf("Версия: %s\n", SFERA_VERSION);
  Console::printf("Chip:   %s rev %d, %lu MHz\n", ESP.getChipModel(), ESP.getChipRevision(),
              (unsigned long)ESP.getCpuFreqMHz());
  Console::printf("Flash:  %lu MB\n", (unsigned long)(ESP.getFlashChipSize() / (1024 * 1024)));
  Console::printf("PSRAM:  %lu KB (свободно %lu KB)\n", (unsigned long)(ESP.getPsramSize() / 1024),
              (unsigned long)(ESP.getFreePsram() / 1024));
  Console::printf("Heap:   свободно %lu KB\n", (unsigned long)(ESP.getFreeHeap() / 1024));
  Console::printf("Модель: %s\n", Detector::hasModel() ? "Edge Impulse" : "нет (тестовый режим)");
  Console::printf("Wake:   '%s', окно команд %d с\n", WAKE_LABEL, LISTEN_WINDOW_MS / 1000);
  Console::printf("Режим:  %s\n", Assistant::stateName());
  Console::printf("Голос:  %u фрагментов в LittleFS\n", (unsigned)Voice::count());
  Console::printf("Громк.: %d/%d\n", Settings::volume(), VOLUME_STEPS);
  WallClock::printStatus();
  Console::printf("Сервер: дома %s, через интернет %s, ключ %s\n",
                  Backend::address().isEmpty() ? "не задан" : Backend::address().c_str(),
                  Backend::remote().isEmpty() ? "не задан" : Backend::remote().c_str(), Backend::hasKey() ? "задан" : "нет");
  Console::printf("Будильников: %u\n", (unsigned)Alarms::count());
  Commands::printAll();
  Console::printf("===========================\n");
}

static void printHelp() {
  Console::printf(
      "Команды Serial:\n"
      "  help          — эта справка\n"
      "  info          — сведения о плате и модели\n"
      "  lvl           — уровень микрофона 5 с (проверка подключения)\n"
      "  beep          — проверка динамиков\n"
      "  spk           — диагностика усилителей: тон 3 с + проверка пинов I2S\n"
      "  wake          — сымитировать wake word\n"
      "  cmd <метка>   — сымитировать команду, например: cmd migni\n"
      "  labels        — классы модели\n"
      "  dbg [on|off]  — печать оценок модели на каждом шаге (без аргумента — переключить)\n"
      "  led           — состояние светодиода (режим, цвет, макс. пауза обновления)\n"
      "  trig [clear]  — выгрузить звук последних всплесков (tools/dump_triggers.py)\n"
      "  trig drop     — забыть сохранённые всплески (перед тихой сессией)\n"
      "  rec <мс>      — записать клип (для tools/record_dataset.py)\n"
      "  kws off|on    — выключить/включить распознавание на время записи датасета\n"
      "  collect on|off — сбор срабатываний: колонка не отвечает, срабатывания в лог\n"
      "  wifi <сеть> <пароль> — подключиться к Wi-Fi (имя с пробелами — в кавычках)\n"
      "  wifi off      — забыть сеть\n"
      "  wifi scan     — какие сети 2,4 ГГц видит плата\n"
      "  time          — время, часовой пояс, состояние Wi-Fi\n"
      "  time ГГГГ-ММ-ДД ЧЧ:ММ — установить время вручную (без Wi-Fi)\n"
      "  tz <POSIX TZ> — часовой пояс, например tz <+04>-4 (Тбилиси)\n"
      "  vol [1-16]    — громкость\n"
      "  say <id …>    — произнести фрагменты, например: say now h14 m25\n"
      "  weather [tomorrow] — погода без сервера, weather home <широта>,<долгота> — город\n"
      "  server        — адреса сервера MiniPC и их состояние\n"
      "  server <IP>[:порт] — домашний адрес (порт по умолчанию 8765), server off — забыть\n"
      "  server remote <https://…> — адрес через интернет (Tailscale Funnel), off — забыть\n"
      "  server key <ключ> — ключ доступа (SFERA_KEY сервера), off — удалить\n"
      "  ask <текст>   — отправить фразу на сервер текстом, как будто её сказали\n"
      "  alarm         — будильники и таймер\n"
      "  remind <сек> <текст> — напоминание (проверка)\n"
      "  alarm ЧЧ:ММ   — поставить будильник (ближайшее такое время)\n"
      "  alarm del ЧЧ:ММ | clear | stop — удалить / удалить все / выключить звонок\n"
      "  timer <сек>   — таймер, timer off — отменить\n"
      "  setup         — точка доступа для настройки с телефона, setup off — выключить\n"
      "  aec           — подавление эха: aec cal — замерить задержку, aec on|off, aec delay <мс>\n"
      "  bt            — Bluetooth-колонка: состояние; bt on|off, bt press power|play|vol+|vol- <мс>, bt wired on|off, bt sync on|off\n"
      "  ota           — обновление прошивки: ota check — проверить GitHub, ota update — обновить\n"
      "  radio         — радио: состояние; radio stop — выключить; radio <путь> — поток с сервера\n");
}

static void showLevel() {
  Console::printf("Уровень микрофона (говорите):\n");
  for (int i = 0; i < 25; i++) {
    const int16_t p = AudioIn::peak();
    char bar[41];
    const int len = min(40, p * 40 / 32767);
    memset(bar, '#', len);
    bar[len] = 0;
    Console::printf("  %5d |%s\n", p, bar);
    delay(200);
  }
}

// `wifi <сеть> <пароль>`, `wifi "<сеть с пробелами>" <пароль>`, `wifi off`.
// Пароль в лог не печатается.
static void handleWifi(char *arg) {
  if (!arg || !*arg) {
    WallClock::printStatus();
    return;
  }
  if (!strcmp(arg, "off")) {
    WallClock::setWifi("", "");
    return;
  }
  if (!strcmp(arg, "scan")) {
    WallClock::scan();
    return;
  }
  String ssid, pass;
  if (*arg == '"') {
    char *end = strchr(arg + 1, '"');
    if (!end) {
      Console::printf("Нет закрывающей кавычки в имени сети\n");
      return;
    }
    *end = 0;
    ssid = arg + 1;
    pass = end + 1;
  } else {
    char *sp = strchr(arg, ' ');
    if (sp) *sp++ = 0;
    ssid = arg;
    pass = sp ? sp : "";
  }
  pass.trim();
  WallClock::setWifi(ssid, pass);
}

static void handleTime(char *arg) {
  if (!arg || !*arg) {
    WallClock::printStatus();
    return;
  }
  int y, mo, d, h, mi;
  if (sscanf(arg, "%d-%d-%d %d:%d", &y, &mo, &d, &h, &mi) == 5 && WallClock::setManual(y, mo, d, h, mi)) {
    WallClock::printStatus();
  } else {
    Console::printf("Формат: time 2026-11-30 14:25\n");
  }
}

static void handleVolume(char *arg) {
  if (arg && *arg) {
    const int v = atoi(arg);
    if (v < 1 || v > VOLUME_STEPS) {
      Console::printf("Громкость 1…%d\n", VOLUME_STEPS);
      return;
    }
    Commands::setVolume(v);
    AudioOut::tone(1000, 150);
  }
  Console::printf("[VOL] громкость %d/%d\n", Settings::volume(), VOLUME_STEPS);
}

// `server`, `server <IP>`, `server off`, `server remote <https://…>|off`,
// `server key <ключ>|off`. Ключ в лог не печатается.
static void handleServer(char *arg) {
  if (arg && !strcmp(arg, "off")) {
    Backend::setAddress("");
    Console::printf("[SRV] домашний адрес забыт\n");
    return;
  }
  if (arg && !strncmp(arg, "remote", 6) && (arg[6] == ' ' || !arg[6])) {
    const char *v = arg[6] ? arg + 7 : "";
    if (!*v) {
      Console::printf("[SRV] через интернет: %s\n", Backend::remote().isEmpty() ? "не задан" : Backend::remote().c_str());
      return;
    }
    Backend::setRemote(strcmp(v, "off") ? v : "");
    Console::printf("[SRV] адрес через интернет: %s\n", Backend::remote().isEmpty() ? "забыт" : Backend::remote().c_str());
    if (Backend::remote().isEmpty()) return;
  } else if (arg && !strncmp(arg, "key", 3) && (arg[3] == ' ' || !arg[3])) {
    const char *v = arg[3] ? arg + 4 : "";
    if (!*v) {
      Console::printf("[SRV] ключ доступа %s\n", Backend::hasKey() ? "задан" : "не задан");
      return;
    }
    Backend::setKey(strcmp(v, "off") ? v : "");
    Console::printf("[SRV] ключ доступа %s\n", Backend::hasKey() ? "сохранён" : "удалён");
  } else if (arg && *arg) {
    Backend::setAddress(arg);
  }
  Backend::printStatus();
}

static void handleAsk(char *arg) {
  if (!Backend::askText(arg)) Console::printf("[SRV] сервер не задан или нет Wi-Fi\n");
}

static void handleAlarm(char *arg) {
  int h, m;
  if (!arg || !*arg) {
    Alarms::print();
  } else if (!strcmp(arg, "clear")) {
    Console::printf("[ALARM] удалено будильников и напоминаний: %d\n", Alarms::clear());
  } else if (!strcmp(arg, "stop")) {
    Alarms::stopRinging();
  } else if (sscanf(arg, "del %d:%d", &h, &m) == 2) {
    Console::printf("[ALARM] удалено: %d\n", Alarms::removeAt(h, m));
  } else if (sscanf(arg, "%d:%d", &h, &m) == 2 && h >= 0 && h < 24 && m >= 0 && m < 60) {
    Alarms::add(h, m, "today");
  } else {
    Console::printf("Формат: alarm 07:30 | alarm del 07:30 | alarm clear | alarm stop\n");
  }
}

static void handleTimer(char *arg) {
  if (arg && !strcmp(arg, "off")) {
    Console::printf(Alarms::cancelTimer() ? "[TIMER] отменён\n" : "[TIMER] таймера нет\n");
  } else if (arg && atoi(arg) > 0) {
    Alarms::startTimer(atoi(arg));
  } else {
    const int32_t left = Alarms::timerLeft();
    if (left < 0) Console::printf("[TIMER] таймера нет\n");
    else Console::printf("[TIMER] осталось %ld с\n", (long)left);
  }
}

static void handleBt(char *arg) {
  char name[8];
  unsigned ms;
  BtSpeaker::Button button;
  if (!arg || !*arg) {
    BtSpeaker::printStatus();
  } else if (!strcmp(arg, "wired on") || !strcmp(arg, "wired off")) {
    BtSpeaker::setWired(!strcmp(arg, "wired on"));
    BtSpeaker::printStatus();
  } else if (!strcmp(arg, "sync on") || !strcmp(arg, "sync off")) {
    BtSpeaker::setSync(!strcmp(arg, "sync on"));
    BtSpeaker::printStatus();
  } else if (sscanf(arg, "press %7s %u", name, &ms) == 2 && BtSpeaker::find(name, button)) {
    if (!BtSpeaker::press(button, ms))
      Console::printf("[BT] не нажала: от 1 до %d мс, и прошлое нажатие должно закончиться\n", BT_PRESS_MAX_MS);
  } else if (!strcmp(arg, "on") || !strcmp(arg, "off")) {
    if (!BtSpeaker::wired()) {
      Console::printf("[BT] сначала bt wired on\n");
      return;
    }
    const BtSpeaker::Start r = BtSpeaker::power(!strcmp(arg, "on"));
    if (r == BtSpeaker::Start::Already) Console::printf("[BT] уже так\n");
    if (r == BtSpeaker::Start::Busy) Console::printf("[BT] прошлое нажатие ещё не закончилось\n");
  } else {
    Console::printf("Формат: bt | bt on | bt off | bt press vol+ 150 | bt press play 2300 | bt wired on | bt sync off\n");
  }
}

static void handleLine(char *line) {
  char *arg = strchr(line, ' ');
  if (arg) {
    *arg++ = 0;
    while (*arg == ' ') arg++;
  }

  if (!strcmp(line, "help") || !strcmp(line, "?")) printHelp();
  else if (!strcmp(line, "info")) printInfo();
  else if (!strcmp(line, "lvl")) showLevel();
  else if (!strcmp(line, "beep")) AudioOut::playStartup();
  else if (!strcmp(line, "spk")) AudioOut::selfTest();
  else if (!strcmp(line, "wake")) Detector::inject(WAKE_LABEL);
  else if (!strcmp(line, "cmd") && arg && *arg) Detector::inject(arg);
  else if (!strcmp(line, "labels")) Detector::printLabels();
  else if (!strcmp(line, "led")) {
    Console::lock();
    Led::printState(Serial);
    Serial.printf("[LOOP] max gap %lu ms\n", (unsigned long)s_loopMaxGap);
    s_loopMaxGap = 0;
    Console::unlock();
  }
  else if (!strcmp(line, "dbg") && arg && (!strcmp(arg, "on") || !strcmp(arg, "off"))) {
    Detector::setDebug(!strcmp(arg, "on"));
    Console::printf("[DBG] %s\n", !strcmp(arg, "on") ? "вкл" : "выкл");
  }
  else if (!strcmp(line, "dbg")) Console::printf("[DBG] %s\n", Detector::toggleDebug() ? "вкл" : "выкл");
  else if (!strcmp(line, "rec") && arg) recordClip(strtoul(arg, nullptr, 10));
  else if (!strcmp(line, "collect") && arg && (!strcmp(arg, "on") || !strcmp(arg, "off"))) {
    Assistant::setCollect(!strcmp(arg, "on"));
    Console::printf("[COLLECT] режим сбора срабатываний %s\n",
                    Assistant::collecting() ? "включён: колонка не отвечает, срабатывания — в лог и `trig`"
                                            : "выключен");
  }
  else if (!strcmp(line, "kws") && arg && (!strcmp(arg, "off") || !strcmp(arg, "on"))) {
    s_kwsOff = !strcmp(arg, "off");
    Detector::setPaused(s_kwsOff);
    Console::printf("[KWS] распознавание %s\n", s_kwsOff ? "выключено (запись датасета)" : "включено");
  }
  else if (!strcmp(line, "cls") && arg) classifyFromSerial(strtoul(arg, nullptr, 10));
  else if (!strcmp(line, "trig") && arg && !strcmp(arg, "drop")) Detector::dropCaptures();
  else if (!strcmp(line, "trig")) Detector::dumpCaptures(arg && !strcmp(arg, "clear"));
  else if (!strcmp(line, "wifi")) handleWifi(arg);
  else if (!strcmp(line, "time")) handleTime(arg);
  else if (!strcmp(line, "tz") && arg && *arg) WallClock::setTimezone(arg);
  else if (!strcmp(line, "vol")) handleVolume(arg);
  else if (!strcmp(line, "say") && arg && *arg) Voice::say(arg);
  else if (!strcmp(line, "server")) handleServer(arg);
  else if (!strcmp(line, "ask") && arg && *arg) handleAsk(arg);
  else if (!strcmp(line, "weather")) {
    float lat, lon;
    if (arg && sscanf(arg, "home %f,%f", &lat, &lon) == 2) LocalWeather::setHome(lat, lon);
    LocalWeather::printStatus();
    if ((!arg || strncmp(arg, "home", 4)) && !LocalWeather::start(arg && !strcmp(arg, "tomorrow")))
      Console::printf("[WX] не могу: нет города или Wi-Fi, или запрос уже идёт\n");
  } else if (!strcmp(line, "alarm")) handleAlarm(arg);
  else if (!strcmp(line, "remind")) {
    int sec = 0, at = 0;
    if (arg) sscanf(arg, "%d %n", &sec, &at);
    if (sec <= 0 || !at || !arg[at]) {
      Console::printf("Формат: remind <секунд> <текст>\n");
    } else {
      const time_t when = time(nullptr) + sec;
      tm t;
      localtime_r(&when, &t);
      Alarms::add(t.tm_hour, t.tm_min, "today", arg + at, t.tm_sec);
    }
  }
  else if (!strcmp(line, "timer")) handleTimer(arg);
  else if (!strcmp(line, "bt")) handleBt(arg);
  else if (!strcmp(line, "aec") && arg && !strcmp(arg, "cal")) {
    if (!Aec::calibrate()) Console::printf("[AEC] замер уже идёт или AEC не запущен\n");
  } else if (!strcmp(line, "aec") && arg && !strcmp(arg, "on")) Aec::setEnabled(true);
  else if (!strcmp(line, "aec") && arg && !strcmp(arg, "off")) Aec::setEnabled(false);
  else if (!strcmp(line, "aec") && arg && !strncmp(arg, "delay ", 6)) Aec::setDelayMs(atoi(arg + 6));
  else if (!strcmp(line, "aec")) Aec::printStatus();
  else if (!strcmp(line, "ota") && arg && !strcmp(arg, "check")) Ota::check(Ota::Source::Serial, false);
  else if (!strcmp(line, "ota") && arg && !strcmp(arg, "update")) Ota::check(Ota::Source::Serial, true);
  else if (!strcmp(line, "ota")) Ota::printStatus();
  else if (!strcmp(line, "radio") && arg && !strcmp(arg, "stop")) Radio::stop();
  else if (!strcmp(line, "radio") && arg && *arg == '/') Radio::play(arg, arg);
  else if (!strcmp(line, "radio")) Radio::printStatus();
  else if (!strcmp(line, "setup") && arg && !strcmp(arg, "off")) Portal::stop();
  else if (!strcmp(line, "setup")) Portal::start("по команде");
  else if (*line) Console::printf("Неизвестная команда '%s'. Введите help\n", line);
}

static void pollSerial() {
  static char line[160];  // `wifi` с длинным паролем
  static size_t len = 0;
  static int escape = 0;
  while (Serial.available()) {
    const char c = (char)Serial.read();
    // Конец строки — и \n (скрипты), и \r (Enter в мониторе PlatformIO).
    // Пустые строки пропускаем, чтобы \r\n не давал двух команд.
    if (c == '\r' || c == '\n') {
      if (len) {
        line[len] = 0;
        handleLine(line);
        len = 0;
      }
    } else if (c == '\b' || c == 0x7f) {
      // Backspace в мониторе приходит символом: стираем, а не добавляем в строку
      if (len) len--;
    } else if ((uint8_t)c < 0x20) {
      // Прочие управляющие коды (стрелки — ESC-последовательности и т. п.)
      // пропускаем: иначе «wifi» с невидимым символом — неизвестная команда,
      // а пароль сохраняется испорченным
      if (c == 0x1b) escape = 2;
    } else if (escape) {
      escape--;  // хвост ESC-последовательности стрелки: «[A», «[D»…
    } else if (len < sizeof(line) - 1) {
      line[len++] = c;
    }
  }
}

void setup() {
  Serial.setRxBufferSize(16384);  // для `cls`: клип приходит потоком без управления потоком
#if ARDUINO_USB_MODE && ARDUINO_USB_CDC_ON_BOOT
  // Логи пишутся без ожидания (log.cpp): запас, чтобы пачка строк не обрезалась
  Serial.setTxBufferSize(8192);
#endif
  Serial.begin(SERIAL_BAUD);
  const uint32_t start = millis();
  while (!Serial && millis() - start < 2000) {
  }

  Console::begin();
  Settings::begin();
  BtSpeaker::begin();
  Led::begin();

  if (!psramFound()) {
    Console::printf("[SYS] PSRAM не найдена! Проверьте memory_type = qio_opi в platformio.ini\n");
  }

  s_events = xQueueCreate(8, sizeof(DetectionEvent));

  Aec::begin();  // до звука и микрофона: они сразу пишут в AEC
  const bool spkOk = AudioOut::begin();
  AudioOut::setVolume(Settings::volume());
  const bool micOk = AudioIn::begin();
  Detector::begin(s_events);
  Assistant::begin(s_events);
  WallClock::begin();
  Backend::begin();
  Radio::begin();
  Alarms::begin();
  Portal::begin();
  Ota::begin();

  printInfo();
  printHelp();

  // После ночного обновления — без сигнала: все спят
  if (spkOk && !Ota::quietBoot()) AudioOut::playStartup();
  if (!micOk) {
    Led::blink(10, 255, 0, 0);
    AudioOut::playError();
  }
}

void loop() {
  static uint32_t last = 0;
  const uint32_t now = millis();
  if (last && now - last > s_loopMaxGap) s_loopMaxGap = now - last;
  last = now;
  pollSerial();
  WallClock::update(now);
  Alarms::update(now);
  BtSpeaker::update(now);
  Portal::update(now);
  Ota::update(now);
  // /update в боте Telegram: проверить GitHub, результат уйдёт в чат
  if (Backend::takeUpdateCommand() && !Ota::check(Ota::Source::Telegram))
    Backend::report("Сейчас не получится проверить обновления: уже идёт проверка или обновление, или нет Wi-Fi.");
  // Мёртвая станция: радио выключилось само — сказать почему
  static char deadStation[48];
  if (Radio::takeDead(deadStation, sizeof(deadStation))) {
    char text[112];
    snprintf(text, sizeof(text), "Станция %s сейчас не отвечает.", deadStation);
    if (!Backend::say(text)) AudioOut::playError();
  }
  float lat, lon;
  if (Backend::takeHome(lat, lon)) LocalWeather::setHome(lat, lon);
  LocalWeather::update();
  Assistant::update(now);  // светодиод обновляет своя задача (led.cpp)
  delay(5);
}
