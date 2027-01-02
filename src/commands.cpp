#include "commands.h"

#include <WiFi.h>

#include "alarms.h"
#include "audio_out.h"
#include "bt_speaker.h"
#include "config.h"
#include "led.h"
#include "local_weather.h"
#include "log.h"
#include "radio.h"
#include "server_link.h"
#include "setup_portal.h"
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
static int applyVolume(int level) {
  level = constrain(level, 1, VOLUME_STEPS);
  if (level != Settings::volume()) {
    Settings::setVolume(level);
    AudioOut::setVolume(level);
  }
  return level;
}

int Commands::setVolume(int level) {
  level = applyVolume(level);
  BtSpeaker::alignVolume();
  return level;
}

int Commands::changeVolume(int steps) {
  const int want = Settings::volume() + steps;
  const int level = applyVolume(want);
  // Ниже первого шага у SFERA некуда, а у колонки есть ноль: лишнее нажатие
  // развело бы громкости на шаг. Сверху лишние нажатия не мешают
  if (want < 1) BtSpeaker::alignVolume();
  else BtSpeaker::changeVolume(steps);
  return level;
}

// Короткий тон на новой громкости — так слышно, что изменилось
static uint32_t changeVolume(int delta) {
  const int was = Settings::volume();
  const int now = Commands::changeVolume(delta);
  if (now == was) {
    Console::printf("[VOL] уже %s: %d/%d\n", delta > 0 ? "максимум" : "минимум", now, VOLUME_STEPS);
    AudioOut::tone(0, 120);
    AudioOut::playError();
    return 420;
  }
  Console::printf("[VOL] громкость %d/%d\n", now, VOLUME_STEPS);
  AudioOut::tone(0, 120);  // пауза после сигнала «команда принята»
  AudioOut::tone(1000, 150);
  return 270;
}

static uint32_t cmdVolumeUp() { return changeVolume(+1); }
static uint32_t cmdVolumeDown() { return changeVolume(-1); }

// «Стоп» выключает звонок будильника или таймера и прерывает то, что колонка
// говорит или играет
static uint32_t cmdStop() {
  // Звонок поверх радио: «Стоп» выключает звонок, радио потом продолжится
  if (!Alarms::ringing()) Radio::stop();
  Alarms::stopRinging();
  AudioOut::stop();
  return 0;
}

// Два коротких тона — «сделано»: когда сказать словами не получилось
static uint32_t done() {
  AudioOut::tone(0, 120);
  AudioOut::tone(1320, 90);
  AudioOut::tone(0, 60);
  AudioOut::tone(1760, 120);
  return 390;
}

// Сказать, что сделано: один тон не объясняет, отменён таймер или нет.
// Фрагмента может не быть (прошивка обновилась по воздуху, uploadfs не делали) —
// тогда голосом сервера, а без него — тонами
static uint32_t doneSay(const char *id, const char *text) {
  if (Voice::has(id)) return Voice::say(id);
  if (Backend::say(text)) return 0;
  return done();
}

// --- Bluetooth-колонка --------------------------------------------------------
static uint32_t bluetooth(bool on) {
  const char *phrase = on ? "bt_on" : "bt_off";
  if (!BtSpeaker::wired()) {
    Console::printf("[BT] колонка не подключена (bt wired on) — только ответ голосом\n");
    return Voice::say(phrase);
  }
  switch (BtSpeaker::power(on)) {
    case BtSpeaker::Start::Started:
      return Voice::say(phrase);
    case BtSpeaker::Start::Already:
      Console::printf("[BT] колонка уже %s\n", on ? "включена" : "выключена");
      if (Backend::say(on ? "Блютуз уже включён." : "Блютуз уже выключен.")) return 0;
      return done();
    case BtSpeaker::Start::Busy:
      Console::printf("[BT] прошлое нажатие ещё не закончилось\n");
      break;
  }
  AudioOut::playError();
  return 300;
}
static uint32_t cmdBtOn() { return bluetooth(true); }
static uint32_t cmdBtOff() { return bluetooth(false); }

// --- Нет связи ------------------------------------------------------------------
static uint32_t s_offlineUntil = 0;

static uint32_t sayOfflineIds(const char *ids) {
  const uint32_t ms = Voice::say(ids);
  s_offlineUntil = millis() + ms + 500;  // с запасом на очередь звука
  return ms;
}

bool Commands::sayingOffline() { return AudioOut::isBusy() && (int32_t)(s_offlineUntil - millis()) > 0; }

uint32_t Commands::sayOffline(bool brief) {
  static bool said = false;
  static uint32_t saidAt = 0;
  const uint32_t now = millis();
  if (WiFi.status() != WL_CONNECTED) {
    static uint32_t askedAt = 0;
    const bool again = askedAt && now - askedAt < OFFLINE_ASK_AGAIN_MS;
    askedAt = again ? 0 : now;
    if (again && Portal::offerSetup()) return 0;
    return sayOfflineIds("no_wifi");
  }
  if (brief || (said && now - saidAt < OFFLINE_HELP_EVERY_MS)) return sayOfflineIds("no_server");
  said = true;
  saidAt = now;
  return sayOfflineIds("no_server no_server_help");
}

// --- Погода — через сервер (ответ придёт позже и проиграется сам) -------------
static uint32_t weather(const char *when) {
  char json[64];
  snprintf(json, sizeof(json), "{\"intent\":\"weather\",\"when\":\"%s\"}", when);
  const bool tomorrow = !strcmp(when, "tomorrow");
  if (Backend::intent(json)) {
    LocalWeather::remember(tomorrow, Backend::generation());
    return 0;
  }
  Console::printf("[CMD] погода: сервер не задан или нет Wi-Fi\n");
  if (LocalWeather::start(tomorrow)) return 0;
  // Погоду плата узнаёт точно — это просьба об интернете: сразу к настройке
  if (WiFi.status() != WL_CONNECTED && Portal::offerSetup()) return 0;
  return Commands::sayOffline();
}
static uint32_t cmdWeatherNow() { return weather("now"); }
static uint32_t cmdWeatherTomorrow() { return weather("tomorrow"); }

// --- Будильники и таймер (ставятся голосом через сервер) ----------------------
static uint32_t cmdSnooze() {
  const bool timer = Alarms::ringingTimer();
  if (Alarms::snooze()) {
    return timer ? doneSay("snooze_timer", "Таймер ещё на пять минут.")
                 : doneSay("snooze_alarm", "Отложила на десять минут.");
  }
  return Voice::say("no_alarm_ringing");
}

static uint32_t cmdCancelAlarm() {
  if (Alarms::ringing()) {
    Alarms::stopRinging();
    return doneSay("ring_off", "Выключила.");
  }
  if (Alarms::removeNext(Alarms::Which::Alarm)) return doneSay("alarm_off", "Будильник отменён.");
  return Voice::say("no_alarm");
}

static uint32_t cmdCancelTimer() {
  if (Alarms::cancelTimer()) return doneSay("timer_off", "Таймер отменён.");
  return Voice::say("no_timer");
}

uint32_t Commands::timerLeft() {
  const int32_t left = Alarms::timerLeft();
  if (left < 0) return Voice::say("no_timer");
  if (const uint32_t ms = Voice::sayTimerLeft(left)) return ms;
  // Фрагментов ещё нет (прошивка обновилась по воздуху) — голосом сервера
  char json[64];
  snprintf(json, sizeof(json), "{\"intent\":\"timer_left\",\"seconds\":%ld}", (long)left);
  if (Backend::intent(json)) return 0;
  return done();
}

// «Сколько осталось»: таймера нет, но есть напоминание или будильник — о них
// скажет сервер
static uint32_t cmdTimerLeft() {
  if (Alarms::timerLeft() < 0 && Alarms::count() && Backend::intent(Alarms::leftJson("left").c_str())) return 0;
  return Commands::timerLeft();
}

// ===========================================================================
// Список команд. Новая команда:
//   1. добавьте класс в commands.yaml, соберите датасет и переобучите модель;
//   2. напишите обработчик выше и добавьте строку сюда.
// ===========================================================================
static const Command kCommands[] = {
    {"migni", "Мигни светодиодом", cmdBlink, false, true},
    {"time", "Сколько сейчас времени", cmdTime},
    {"date", "Какое сегодня число", cmdDate},
    {"weather_now", "Какая сейчас погода", cmdWeatherNow, true},
    {"weather_tomorrow", "Какая завтра погода", cmdWeatherTomorrow, true},
    {"bt_on", "Включи блютуз", cmdBtOn},
    {"bt_off", "Выключи блютуз", cmdBtOff},
    {"volume_up", "Громче", cmdVolumeUp, false, true},
    {"volume_down", "Тише", cmdVolumeDown, false, true},
    {"stop", "Стоп", cmdStop, false, true},
    {"snooze", "Отложи", cmdSnooze},
    {"cancel_alarm", "Отмени будильник", cmdCancelAlarm},
    {"cancel_timer", "Отмени таймер", cmdCancelTimer},
    {"timer_left", "Сколько осталось", cmdTimerLeft},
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
