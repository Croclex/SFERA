#include "alarms.h"

#include <ArduinoJson.h>

#include "audio_in.h"
#include "audio_out.h"
#include "config.h"
#include "detector.h"
#include "led.h"
#include "log.h"
#include "server_link.h"
#include "settings.h"
#include "wall_clock.h"

namespace {

struct Alarm {
  int64_t at;      // время срабатывания, секунды Unix
  char note[64];   // пусто — будильник, иначе напоминание
};

enum class Ring : uint8_t { None, Alarm, Timer };

Alarm s_alarms[ALARM_MAX];
size_t s_count = 0;

Ring s_ring = Ring::None;
bool s_held = false;
uint32_t s_ringStart = 0;
uint32_t s_nextPattern = 0;
char s_ringNote[64] = "";

bool s_timerOn = false;
uint32_t s_timerEnd = 0;  // millis()
int64_t s_timerAt = 0;    // то же в секундах Unix, как в NVS; 0 — ещё не сохранён
int64_t s_timerRestore = 0;  // таймер из NVS ждёт, пока станет известно время
uint32_t s_lastCheck = 0;

void save() { Settings::saveBlob("alarms", s_alarms, s_count * sizeof(Alarm)); }

void saveTimer(int64_t at) {
  if (at == s_timerAt) return;
  s_timerAt = at;
  Settings::saveBlob("timer", &at, at ? sizeof(at) : 0);
}

void sortAlarms() {
  for (size_t i = 1; i < s_count; i++) {
    for (size_t j = i; j > 0 && s_alarms[j].at < s_alarms[j - 1].at; j--) std::swap(s_alarms[j], s_alarms[j - 1]);
  }
}

bool matches(const Alarm &a, Alarms::Which w) {
  if (w == Alarms::Which::Alarm) return !a.note[0];
  if (w == Alarms::Which::Reminder) return a.note[0];
  return true;
}

void removeIndex(size_t i) {
  for (size_t k = i + 1; k < s_count; k++) s_alarms[k - 1] = s_alarms[k];
  s_count--;
}

const char *dayOf(time_t at) {
  const time_t now = time(nullptr);
  tm a, n;
  localtime_r(&at, &a);
  localtime_r(&now, &n);
  // разница календарных дней
  a.tm_hour = n.tm_hour = 12;
  a.tm_min = n.tm_min = a.tm_sec = n.tm_sec = 0;
  const long days = lround(difftime(mktime(&a), mktime(&n)) / 86400.0);
  return days <= 0 ? "today" : days == 1 ? "tomorrow" : days == 2 ? "after_tomorrow" : "";
}

void startRing(Ring kind, const char *note) {
  s_ring = kind;
  s_held = false;
  s_ringStart = millis();
  s_nextPattern = 0;
  strlcpy(s_ringNote, note ? note : "", sizeof(s_ringNote));
  AudioOut::stop();
}

void playPattern() {
  // ~1 с звонка и пауза: в паузах детектор слышит «Привет, Сфера» и «Стоп»
  if (s_ring == Ring::Timer) {
    for (int k = 0; k < 3; k++) {
      AudioOut::tone(1568, 120);
      AudioOut::tone(0, 80);
    }
  } else {
    for (int k = 0; k < 2; k++) {
      AudioOut::tone(988, 150);
      AudioOut::tone(1319, 150);
      AudioOut::tone(0, 100);
    }
  }
  Led::blink(2, 255, 120, 0, 150, 150);
}

// Раз в секунду, когда время известно: вернуть таймер после перезагрузки и
// сохранить тот, что запустили, пока часов не было
void syncTimer() {
  const int64_t now = time(nullptr);
  if (s_timerRestore) {
    const int64_t left = s_timerRestore - now;
    s_timerRestore = 0;
    if (left > 0) {
      s_timerOn = true;
      s_timerEnd = millis() + (uint32_t)left * 1000;
      Console::printf("[TIMER] продолжаю после перезагрузки: осталось %ld с\n", (long)left);
      return;
    }
    saveTimer(0);
    if (-left > TIMER_MISSED_MAX_S) {
      Console::printf("[TIMER] закончился без питания %ld мин назад — забываю\n", (long)(-left / 60));
      return;
    }
    Console::printf("[TIMER] закончился без питания %ld с назад — звоню\n", (long)-left);
    startRing(Ring::Timer, nullptr);
  } else if (s_timerOn && !s_timerAt) {
    saveTimer(now + Alarms::timerLeft());
  }
}

void fire(const Alarm &a) {
  tm t;
  const time_t at = (time_t)a.at;
  localtime_r(&at, &t);
  if (a.note[0]) {
    Console::printf("[ALARM] напоминание %02d:%02d: %s\n", t.tm_hour, t.tm_min, a.note);
    // Голосом через сервер; без сервера — обычный звонок
    char text[96];
    snprintf(text, sizeof(text), "Напоминаю: %s", a.note);
    AudioOut::tone(1319, 120);
    AudioOut::tone(1760, 200);
    if (Backend::say(text)) return;
  } else {
    Console::printf("[ALARM] будильник %02d:%02d\n", t.tm_hour, t.tm_min);
  }
  startRing(Ring::Alarm, a.note);
}

}  // namespace

void Alarms::begin() {
  const size_t got = Settings::loadBlob("alarms", s_alarms, sizeof(s_alarms));
  s_count = got / sizeof(Alarm);
  sortAlarms();
  if (s_count) Console::printf("[ALARM] будильников в памяти: %u\n", (unsigned)s_count);
  int64_t at = 0;
  if (Settings::loadBlob("timer", &at, sizeof(at)) == sizeof(at)) s_timerAt = s_timerRestore = at;
}

void Alarms::update(uint32_t nowMs) {
  // Таймер
  if (s_timerOn && (int32_t)(nowMs - s_timerEnd) >= 0) {
    s_timerOn = false;
    saveTimer(0);
    Console::printf("[TIMER] время вышло\n");
    startRing(Ring::Timer, nullptr);
  }

  // Будильники — раз в секунду
  if (nowMs - s_lastCheck >= 1000) {
    s_lastCheck = nowMs;
    tm t;
    const bool clock = WallClock::now(t);
    if (clock) syncTimer();
    if (s_count && clock) {
      const time_t now = time(nullptr);
      bool changed = false;
      while (s_count && s_alarms[0].at <= now) {
        const Alarm a = s_alarms[0];
        removeIndex(0);
        changed = true;
        if (now - a.at > ALARM_MISSED_MAX_S) {
          Console::printf("[ALARM] пропущен (плата была выключена): %s\n", a.note[0] ? a.note : "будильник");
          continue;
        }
        fire(a);
      }
      if (changed) save();
    }
  }

  // Звонок
  if (s_ring == Ring::None) return;
  // Своё «сейчас»: звонок мог начаться строкой выше, уже после начала loop(), и
  // разность с nowMs ушла бы в минус — «звонит уже 5 минут»
  nowMs = millis();
  if (nowMs - s_ringStart >= ALARM_RING_MAX_MS) {
    Console::printf("[ALARM] звонок без ответа %d мин — выключаю\n", ALARM_RING_MAX_MS / 60000);
    stopRinging();
    return;
  }
  // Пока слышен писк, команды модели — её же ошибки на нём
  if (!s_held && AudioOut::isBusy()) {
    Detector::ignoreCommandsBefore(AudioIn::position() + RING_TAIL_MS * AUDIO_SAMPLE_RATE / 1000);
  }
  if (!s_held && (int32_t)(nowMs - s_nextPattern) >= 0 && !AudioOut::isBusy()) {
    playPattern();
    s_nextPattern = nowMs + ALARM_PERIOD_MS;
  }
}

bool Alarms::add(int hour, int minute, const char *day, const char *note, int second) {
  tm t;
  if (!WallClock::now(t)) {
    Console::printf("[ALARM] часы не установлены — будильник поставить нельзя\n");
    return false;
  }
  if (s_count >= ALARM_MAX) {
    Console::printf("[ALARM] уже %d будильников — больше нельзя\n", ALARM_MAX);
    return false;
  }
  const time_t now = time(nullptr);
  int offset = 0;
  if (day && !strcmp(day, "tomorrow")) offset = 1;
  else if (day && !strcmp(day, "after_tomorrow")) offset = 2;
  t.tm_mday += offset;
  t.tm_hour = constrain(hour, 0, 23);
  t.tm_min = constrain(minute, 0, 59);
  t.tm_sec = constrain(second, 0, 59);
  t.tm_isdst = -1;
  time_t at = mktime(&t);
  if (at <= now) {  // часы платы и сервера могут чуть расходиться
    t.tm_mday += 1;
    at = mktime(&t);
  }

  Alarm &a = s_alarms[s_count++];
  a.at = at;
  strlcpy(a.note, note ? note : "", sizeof(a.note));
  sortAlarms();
  save();
  localtime_r(&at, &t);
  Console::printf("[ALARM] %s на %04d-%02d-%02d %02d:%02d:%02d%s%s\n", note && *note ? "напоминание" : "будильник",
                  t.tm_year + 1900, t.tm_mon + 1, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec, note && *note ? ": " : "",
                  note ? note : "");
  return true;
}

int Alarms::removeAt(int hour, int minute, Which which) {
  int n = 0;
  for (size_t i = 0; i < s_count;) {
    tm t;
    const time_t at = (time_t)s_alarms[i].at;
    localtime_r(&at, &t);
    if (t.tm_hour == hour && t.tm_min == minute && matches(s_alarms[i], which)) {
      removeIndex(i);
      n++;
    } else {
      i++;
    }
  }
  if (n) save();
  return n;
}

bool Alarms::removeNext(Which which) {
  for (size_t i = 0; i < s_count; i++) {  // список отсортирован по времени
    if (matches(s_alarms[i], which)) {
      removeIndex(i);
      save();
      return true;
    }
  }
  return false;
}

int Alarms::clear(Which which) {
  int n = 0;
  for (size_t i = 0; i < s_count;) {
    if (matches(s_alarms[i], which)) {
      removeIndex(i);
      n++;
    } else {
      i++;
    }
  }
  if (n) save();
  return n;
}

size_t Alarms::count() { return s_count; }

String Alarms::listJson() {
  JsonDocument doc;
  doc["intent"] = "alarm_list";
  JsonArray arr = doc["alarms"].to<JsonArray>();
  for (size_t i = 0; i < s_count; i++) {
    if (s_alarms[i].note[0]) continue;  // напоминания в список будильников не входят
    tm t;
    const time_t at = (time_t)s_alarms[i].at;
    localtime_r(&at, &t);
    JsonObject o = arr.add<JsonObject>();
    o["hour"] = t.tm_hour;
    o["minute"] = t.tm_min;
    o["day"] = dayOf(at);
  }
  String out;
  serializeJson(doc, out);
  return out;
}

void Alarms::print() {
  if (!s_count) Console::printf("[ALARM] будильников нет\n");
  for (size_t i = 0; i < s_count; i++) {
    tm t;
    const time_t at = (time_t)s_alarms[i].at;
    localtime_r(&at, &t);
    Console::printf("[ALARM] %u. %04d-%02d-%02d %02d:%02d %s\n", (unsigned)(i + 1), t.tm_year + 1900, t.tm_mon + 1,
                    t.tm_mday, t.tm_hour, t.tm_min, s_alarms[i].note);
  }
  if (s_timerOn) Console::printf("[TIMER] осталось %ld с\n", (long)timerLeft());
  if (s_timerRestore) Console::printf("[TIMER] есть сохранённый, продолжу, когда узнаю время\n");
  if (s_ring != Ring::None) Console::printf("[ALARM] звонит%s\n", s_held ? " (на паузе)" : "");
}

bool Alarms::ringing() { return s_ring != Ring::None; }
bool Alarms::ringingTimer() { return s_ring == Ring::Timer; }
bool Alarms::held() { return s_ring != Ring::None && s_held; }

void Alarms::resume() {
  if (!held()) return;
  s_held = false;
  s_nextPattern = millis();
  Console::printf("[ALARM] звоню дальше\n");
}

void Alarms::hold() {
  if (s_ring == Ring::None) return;
  s_held = true;
  AudioOut::stop();
}

void Alarms::stopRinging() {
  if (s_ring == Ring::None) return;
  s_ring = Ring::None;
  s_held = false;
  AudioOut::stop();
  Console::printf("[ALARM] звонок выключен\n");
}

bool Alarms::snooze() {
  if (s_ring == Ring::Timer) {
    stopRinging();
    startTimer(TIMER_SNOOZE_MIN * 60);
    return true;
  }
  if (s_ring != Ring::Alarm) return false;
  const String note = s_ringNote;
  stopRinging();
  tm t;
  if (!WallClock::now(t)) return false;
  t.tm_min += ALARM_SNOOZE_MIN;
  mktime(&t);  // нормализует переход через час и сутки
  return add(t.tm_hour, t.tm_min, "today", note.c_str(), t.tm_sec);
}

void Alarms::startTimer(uint32_t seconds) {
  s_timerOn = true;
  s_timerEnd = millis() + seconds * 1000;
  s_timerRestore = 0;  // новый таймер заменяет прежний
  tm t;
  saveTimer(WallClock::now(t) ? (int64_t)time(nullptr) + seconds : 0);
  Console::printf("[TIMER] на %lu с\n", (unsigned long)seconds);
}

bool Alarms::cancelTimer() {
  const bool was = s_timerOn || s_timerRestore || s_ring == Ring::Timer;
  s_timerOn = false;
  s_timerRestore = 0;
  saveTimer(0);
  if (s_ring == Ring::Timer) stopRinging();
  return was;
}

int32_t Alarms::timerLeft() {
  if (!s_timerOn) return -1;
  return (int32_t)(s_timerEnd - millis() + 999) / 1000;
}
