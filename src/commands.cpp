#include "commands.h"

#include "audio_out.h"
#include "config.h"
#include "led.h"
#include "log.h"
#include "settings.h"
#include "voice.h"
#include "wall_clock.h"

// ===========================================================================
// Обработчики команд. Возвращают, сколько мс ещё длится ответ (голос, своя
// анимация): окно ожидания следующей команды отсчитывается после него.
// Голосовые фрагменты: data/v (tools/build_voice.py, раздел voice в
// commands.yaml).
// ===========================================================================

// Мигание делает общая белая вспышка, которой ассистент отвечает на любую
// распознанную команду (Led::flash), поэтому здесь больше ничего не нужно.
static uint32_t cmdBlink() { return 0; }

// --- Время и дата -------------------------------------------------------------
static uint32_t cmdTime() {
  tm t;
  if (!WallClock::now(t)) return Voice::say("no_time");
  Console::printf("[CMD] сейчас %02d:%02d\n", t.tm_hour, t.tm_min);
  return Voice::sayTime(t);
}

static uint32_t cmdDate() {
  tm t;
  if (!WallClock::now(t)) return Voice::say("no_time");
  Console::printf("[CMD] сегодня %04d-%02d-%02d\n", t.tm_year + 1900, t.tm_mon + 1, t.tm_mday);
  return Voice::sayDate(t);
}

// --- Громкость ----------------------------------------------------------------
// Короткий тон на новой громкости — так слышно, что изменилось
static uint32_t changeVolume(int delta) {
  const int was = Settings::volume();
  const int now = constrain(was + delta, 1, VOLUME_STEPS);
  if (now == was) {
    Console::printf("[VOL] уже %s: %d/%d\n", delta > 0 ? "максимум" : "минимум", now, VOLUME_STEPS);
    AudioOut::tone(0, 120);
    AudioOut::playError();
    return 420;
  }
  Settings::setVolume(now);
  AudioOut::setVolume(now);
  Console::printf("[VOL] громкость %d/%d\n", now, VOLUME_STEPS);
  AudioOut::tone(0, 120);  // пауза после сигнала «команда принята»
  AudioOut::tone(1000, 150);
  return 270;
}

static uint32_t cmdVolumeUp() { return changeVolume(+1); }
static uint32_t cmdVolumeDown() { return changeVolume(-1); }

// «Стоп» прерывает то, что колонка говорит или играет. Позже — и звонок
// будильника, и музыку.
static uint32_t cmdStop() {
  AudioOut::stop();
  return 0;
}

// --- Заглушки до следующих этапов -----------------------------------------------
// Блютуз внешней колонки: способ управления ещё не выбран (ESP32-S3 не умеет
// классический Bluetooth). Пока только ответ голосом.
static uint32_t cmdBtOn() {
  Console::printf("[BT] заглушка: включить блютуз внешней колонки\n");
  return Voice::say("bt_on");
}

static uint32_t cmdBtOff() {
  Console::printf("[BT] заглушка: выключить блютуз внешней колонки\n");
  return Voice::say("bt_off");
}

// Погода — через сервер на MiniPC (этапы 5–6)
static uint32_t cmdWeather() { return Voice::say("weather_na"); }

// Будильники и таймеры ставятся голосом через сервер (этап 6). Пока их не
// бывает, поэтому ответ один.
static uint32_t cmdSnooze() { return Voice::say("no_alarm_ringing"); }
static uint32_t cmdCancelAlarm() { return Voice::say("no_alarm"); }
static uint32_t cmdNoTimer() { return Voice::say("no_timer"); }

// ===========================================================================
// Список команд. Новая команда:
//   1. добавьте класс в commands.yaml, соберите датасет и переобучите модель;
//   2. напишите обработчик выше и добавьте строку сюда.
// ===========================================================================
static const Command kCommands[] = {
    {"migni", "Мигни светодиодом", cmdBlink},
    {"time", "Сколько сейчас времени", cmdTime},
    {"date", "Какое сегодня число", cmdDate},
    {"weather_now", "Какая сейчас погода", cmdWeather},
    {"weather_tomorrow", "Какая завтра погода", cmdWeather},
    {"bt_on", "Включи блютуз", cmdBtOn},
    {"bt_off", "Выключи блютуз", cmdBtOff},
    {"volume_up", "Громче", cmdVolumeUp},
    {"volume_down", "Тише", cmdVolumeDown},
    {"stop", "Стоп", cmdStop},
    {"snooze", "Отложи", cmdSnooze},
    {"cancel_alarm", "Отмени будильник", cmdCancelAlarm},
    {"cancel_timer", "Отмени таймер", cmdNoTimer},
    {"timer_left", "Сколько осталось", cmdNoTimer},
};

const Command *Commands::find(const char *label) {
  for (const Command &c : kCommands) {
    if (strcmp(c.label, label) == 0) return &c;
  }
  return nullptr;
}

void Commands::printAll() {
  Console::printf("Команды:\n");
  for (const Command &c : kCommands) {
    Console::printf("  %-16s «%s»\n", c.label, c.phrase);
  }
}
