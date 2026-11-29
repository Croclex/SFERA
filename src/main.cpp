// SFERA — офлайн-умная колонка на ESP32-S3 N16R8
//
//   INMP441 ─I2S0─▶ кольцевой буфер ─▶ Edge Impulse KWS ─▶ события
//                                                           │
//   MAX98357 ×2 ◀─I2S1─ сигналы ◀── конечный автомат ◀──────┘ ──▶ команды
//
// Команды в Serial (monitor 921600): help, info, lvl, wake, cmd <метка>, rec <мс>

#include <Arduino.h>

#include "assistant.h"
#include "audio_in.h"
#include "audio_out.h"
#include "commands.h"
#include "config.h"
#include "detector.h"
#include "led.h"
#include "log.h"

static QueueHandle_t s_events = nullptr;
static uint32_t s_loopMaxGap = 0;  // самая долгая пауза loop(), мс (`led`)

// ---------------------------------------------------------------------------
// Запись звука для датасета: `rec <мс>` → "#WAV <rate> <bytes>\n" + PCM s16le + "\n#END\n"
// Читается скриптом tools/record_dataset.py
// ---------------------------------------------------------------------------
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
  Detector::setPaused(false);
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
  Console::printf("Chip:   %s rev %d, %lu MHz\n", ESP.getChipModel(), ESP.getChipRevision(),
              (unsigned long)ESP.getCpuFreqMHz());
  Console::printf("Flash:  %lu MB\n", (unsigned long)(ESP.getFlashChipSize() / (1024 * 1024)));
  Console::printf("PSRAM:  %lu KB (свободно %lu KB)\n", (unsigned long)(ESP.getPsramSize() / 1024),
              (unsigned long)(ESP.getFreePsram() / 1024));
  Console::printf("Heap:   свободно %lu KB\n", (unsigned long)(ESP.getFreeHeap() / 1024));
  Console::printf("Модель: %s\n", Detector::hasModel() ? "Edge Impulse" : "нет (тестовый режим)");
  Console::printf("Wake:   '%s', окно команд %d с\n", WAKE_LABEL, LISTEN_WINDOW_MS / 1000);
  Console::printf("Режим:  %s\n", Assistant::stateName());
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
      "  dbg           — вкл/выкл печать оценок модели на каждом шаге\n"
      "  led           — состояние светодиода (режим, цвет, макс. пауза обновления)\n"
      "  trig [clear]  — выгрузить звук последних всплесков (tools/dump_triggers.py)\n"
      "  trig drop     — забыть сохранённые всплески (перед тихой сессией)\n"
      "  rec <мс>      — записать клип (для tools/record_dataset.py)\n");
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
  else if (!strcmp(line, "dbg")) Console::printf("[DBG] %s\n", Detector::toggleDebug() ? "вкл" : "выкл");
  else if (!strcmp(line, "rec") && arg) recordClip(strtoul(arg, nullptr, 10));
  else if (!strcmp(line, "cls") && arg) classifyFromSerial(strtoul(arg, nullptr, 10));
  else if (!strcmp(line, "trig") && arg && !strcmp(arg, "drop")) Detector::dropCaptures();
  else if (!strcmp(line, "trig")) Detector::dumpCaptures(arg && !strcmp(arg, "clear"));
  else if (*line) Console::printf("Неизвестная команда '%s'. Введите help\n", line);
}

static void pollSerial() {
  static char line[64];
  static size_t len = 0;
  while (Serial.available()) {
    const char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      line[len] = 0;
      handleLine(line);
      len = 0;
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
  Led::begin();

  if (!psramFound()) {
    Console::printf("[SYS] PSRAM не найдена! Проверьте memory_type = qio_opi в platformio.ini\n");
  }

  s_events = xQueueCreate(8, sizeof(DetectionEvent));

  const bool spkOk = AudioOut::begin();
  const bool micOk = AudioIn::begin();
  Detector::begin(s_events);
  Assistant::begin(s_events);

  printInfo();
  printHelp();

  if (spkOk) AudioOut::playStartup();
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
  Assistant::update(now);  // светодиод обновляет своя задача (led.cpp)
  delay(5);
}
