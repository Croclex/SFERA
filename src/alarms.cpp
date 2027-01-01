#include "alarms.h"

#include <ArduinoJson.h>
#include <LittleFS.h>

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

// Последнее поставленное напоминание — для removeReminder
int64_t s_lastAt = 0;
char s_lastNote[64] = "";
uint32_t s_lastSetMs = 0;

bool s_timerOn = false;
uint32_t s_timerEnd = 0;  // millis()
int64_t s_timerAt = 0;    // то же в секундах Unix, как в NVS; 0 — ещё не сохранён
int64_t s_timerRestore = 0;  // таймер из NVS ждёт, пока станет известно время
uint32_t s_lastCheck = 0;

// Напоминание, которое сейчас озвучивает сервер: не ответит — звоним
bool s_saying = false;
uint32_t s_sayGen = 0;
uint32_t s_sayStart = 0;
char s_sayNote[64] = "";

// Сохранение голоса напоминаний
uint32_t s_voiceNext = 0;                    // не раньше этого millis()
uint32_t s_voiceRetry = REMINDER_RETRY_MS;
bool s_voicePrune = true;                    // пора удалить ненужные файлы


void save() {
  Settings::saveBlob("alarms", s_alarms, s_count * sizeof(Alarm));
  s_voicePrune = true;  // напоминания изменились
  s_voiceNext = 0;
}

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

// «Напоминаю: …». Длинный текст обрезан до 63 байт, возможно посреди буквы:
// такую половинку сервер не примет
void trimLetter(char *out) {
  size_t n = strlen(out), k = n;
  while (k && ((uint8_t)out[k - 1] & 0xC0) == 0x80) k--;  // хвост последней буквы
  if (!k) return;
  const uint8_t lead = out[k - 1];
  const size_t need = lead >= 0xF0 ? 4 : lead >= 0xE0 ? 3 : lead >= 0xC0 ? 2 : 1;
  if (n - (k - 1) < need) out[k - 1] = 0;
}

void reminderText(const char *note, char *out, size_t size) {
  snprintf(out, size, "Напоминаю: %s", note);
  trimLetter(out);
}

String noteText(const Alarm &a) {
  char s[sizeof(a.note)];
  strlcpy(s, a.note, sizeof(s));
  trimLetter(s);
  return s;
}

// Файл с голосом — по тексту: у одинаковых напоминаний он общий
void voicePath(const char *note, char *out, size_t size) {
  uint32_t h = 2166136261u;  // FNV-1a
  for (const char *p = note; *p; p++) h = (h ^ (uint8_t)*p) * 16777619u;
  snprintf(out, size, REMINDER_DIR "/%08lx.ul", (unsigned long)h);
}

bool noteUsed(const char *path) {
  char p[32];
  for (size_t i = 0; i < s_count; i++) {
    if (!s_alarms[i].note[0]) continue;
    voicePath(s_alarms[i].note, p, sizeof(p));
    if (!strcmp(p, path)) return true;
  }
  return false;
}

// Удалить голос напоминаний, которых больше нет
void pruneVoices() {
  if (!LittleFS.exists(REMINDER_DIR)) return;
  char victims[ALARM_MAX][32];
  size_t n = 0;
  File dir = LittleFS.open(REMINDER_DIR);
  for (File f = dir.openNextFile(); f && n < ALARM_MAX; f = dir.openNextFile()) {
    if (!noteUsed(f.path())) strlcpy(victims[n++], f.path(), sizeof(victims[0]));
  }
  dir.close();
  for (size_t i = 0; i < n; i++) LittleFS.remove(victims[i]);
  if (n == ALARM_MAX) s_voicePrune = true;  // остальные — в следующий раз
}

// Раз в секунду: скачать голос напоминаний, у которых его ещё нет (только что
// поставлены, сервера не было, фрагменты залили заново)
void syncVoices() {
  const Backend::SaveState st = Backend::voiceSaved();
  if (st == Backend::SaveState::Running) return;
  if (st == Backend::SaveState::Done) {
    Console::printf("[ALARM] голос напоминания сохранён на плате\n");
    s_voiceRetry = REMINDER_RETRY_MS;
    s_voiceNext = 0;
  } else if (st == Backend::SaveState::Failed) {
    s_voiceNext = millis() + s_voiceRetry;
    s_voiceRetry = min<uint32_t>(s_voiceRetry * 2, REMINDER_RETRY_MAX_MS);
  }
  if (s_ring != Ring::None || s_saying || AudioOut::isBusy() || Backend::busy()) return;
  if (s_voicePrune) {
    s_voicePrune = false;
    pruneVoices();
  }
  if (!Backend::ready() || (s_voiceNext && (int32_t)(millis() - s_voiceNext) < 0)) return;
  for (size_t i = 0; i < s_count; i++) {
    if (!s_alarms[i].note[0]) continue;
    char path[32], text[96];
    voicePath(s_alarms[i].note, path, sizeof(path));
    if (LittleFS.exists(path)) continue;
    reminderText(s_alarms[i].note, text, sizeof(text));
    Backend::saveVoice(text, path);
    return;
  }
}

void fire(const Alarm &a) {
  tm t;
  const time_t at = (time_t)a.at;
  localtime_r(&at, &t);
  if (a.note[0]) {
    Console::printf("[ALARM] напоминание %02d:%02d: %s\n", t.tm_hour, t.tm_min, a.note);
    // Голос уже на плате — сервер не нужен. Нет — просим сервер, а не ответит —
    // обычный звонок (reminderReply, update)
    char text[96], path[32];
    voicePath(a.note, path, sizeof(path));
    AudioOut::tone(1319, 120);
    AudioOut::tone(1760, 200);
    if (LittleFS.exists(path) && AudioOut::playFile(path)) return;
    reminderText(a.note, text, sizeof(text));
    // Прошлое напоминание ещё озвучивается, а новый запрос его отменит
    if (!s_saying && Backend::say(text)) {
      s_saying = true;
      s_sayGen = Backend::generation();
      s_sayStart = millis();
      strlcpy(s_sayNote, a.note, sizeof(s_sayNote));
      return;
    }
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

bool Alarms::reminderReply(uint32_t gen, bool ok) {
  if (!s_saying || gen != s_sayGen) return false;
  s_saying = false;
  if (!ok) {
    Console::printf("[ALARM] сервер не озвучил напоминание — звоню\n");
    startRing(Ring::Alarm, s_sayNote);
  }
  return true;
}

void Alarms::update(uint32_t nowMs) {
  // Ответа не будет: запрос отменён новым разговором или сервер молчит
  if (s_saying && (Backend::generation() != s_sayGen || millis() - s_sayStart > REMINDER_SAY_WAIT_MS)) {
    if (Backend::generation() == s_sayGen) Backend::cancel();  // опоздавший голос не нужен
    reminderReply(s_sayGen, false);
  }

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
    syncVoices();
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
  if (a.note[0]) {
    s_lastAt = a.at;
    strlcpy(s_lastNote, a.note, sizeof(s_lastNote));
    s_lastSetMs = millis();
  }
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

bool Alarms::removeReminder(String &note) {
  const bool undo = s_lastNote[0] && millis() - s_lastSetMs < REMINDER_UNDO_MS;
  int found = -1;
  for (size_t i = 0; i < s_count; i++) {  // по времени, от ближайшего
    const Alarm &a = s_alarms[i];
    if (!a.note[0]) continue;
    if (found < 0) found = i;
    if (undo && a.at == s_lastAt && !strcmp(a.note, s_lastNote)) {
      found = i;
      break;
    }
  }
  s_lastNote[0] = 0;  // повторное «Отмени напоминание» — уже ближайшее
  if (found < 0) return false;
  note = noteText(s_alarms[found]);
  removeIndex(found);
  save();
  return true;
}

size_t Alarms::reminders() {
  size_t n = 0;
  for (size_t i = 0; i < s_count; i++) n += s_alarms[i].note[0] != 0;
  return n;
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

String Alarms::leftJson(const char *intent) {
  JsonDocument doc;
  doc["intent"] = intent;
  if (s_timerOn) doc["timer"] = max<int32_t>(0, timerLeft());
  const time_t now = time(nullptr);
  bool alarm = false, reminder = false;
  for (size_t i = 0; i < s_count; i++) {  // по времени, от ближайшего
    const Alarm &a = s_alarms[i];
    bool &seen = a.note[0] ? reminder : alarm;
    if (seen) continue;
    seen = true;
    doc[a.note[0] ? "reminder" : "alarm"] = (int32_t)max<int64_t>(0, a.at - now);
    if (a.note[0]) doc["text"] = noteText(a);
  }
  String out;
  serializeJson(doc, out);
  return out;
}

String Alarms::remindersJson() {
  JsonDocument doc;
  doc["intent"] = "reminder_list";
  int total = 0;
  for (size_t i = 0; i < s_count; i++) total += s_alarms[i].note[0] != 0;
  doc["total"] = total;
  JsonArray arr = doc["reminders"].to<JsonArray>();
  for (size_t i = 0; i < s_count; i++) {
    if (!s_alarms[i].note[0]) continue;
    tm t;
    const time_t at = (time_t)s_alarms[i].at;
    localtime_r(&at, &t);
    JsonObject o = arr.add<JsonObject>();
    o["hour"] = t.tm_hour;
    o["minute"] = t.tm_min;
    o["day"] = dayOf(at);
    o["text"] = noteText(s_alarms[i]);
    if (measureJson(doc) > Backend::MAX_BODY) {
      arr.remove(arr.size() - 1);
      break;
    }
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
