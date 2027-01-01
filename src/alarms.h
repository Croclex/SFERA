#pragma once

#include <Arduino.h>

// Будильники, напоминания и таймер. Будильники хранятся в NVS и переживают
// перезагрузку (время — абсолютное, поэтому нужны точные часы: NTP или
// `time`). Таймер идёт по millis(), а в NVS лежит время его окончания: после
// перезагрузки он продолжится, как только станет известно время.
namespace Alarms {
// Что удалять: будильники, напоминания или всё
enum class Which : uint8_t { Any, Alarm, Reminder };

void begin();
void update(uint32_t nowMs);  // проверка срабатываний и звонок, из loop()

// day: today / tomorrow / after_tomorrow (как в ответе сервера). Если время
// уже прошло — на сутки позже. note — текст напоминания, nullptr/"" — будильник.
// false: часы не установлены или все ALARM_MAX слотов заняты.
// second — для «через N минут».
bool add(int hour, int minute, const char *day, const char *note = nullptr, int second = 0);
int removeAt(int hour, int minute, Which which = Which::Any);  // сколько удалено
bool removeNext(Which which = Which::Any);                     // ближайший
// «Отмени напоминание»: только что поставленное (REMINDER_UNDO_MS), иначе
// ближайшее. note — о чём оно было
bool removeReminder(String &note);
size_t reminders();
int clear(Which which = Which::Any);                           // сколько удалено
size_t count();
// {"intent":"alarm_list","alarms":[{"hour":7,"minute":30,"day":"tomorrow"}, …]}
String listJson();
// «Сколько осталось»: {"intent":intent,"timer":65,"reminder":70,"text":"…","alarm":3600} —
// секунды до таймера, ближайшего напоминания и будильника; чего нет — без ключа
String leftJson(const char *intent);
// {"intent":"reminder_list","total":7,"reminders":[{"hour":…,"minute":…,"day":…,"text":"…"}, …]} —
// ближайшие, сколько помещается в запрос
String remindersJson();
void print();

// Ответ сервера на просьбу озвучить напоминание (gen — номер запроса): не
// вышло — колонка звонит. true — ответ был на напоминание
bool reminderReply(uint32_t gen, bool ok);

// Звонок (будильник или таймер)
bool ringing();
bool ringingTimer();  // звенит именно таймер
bool held();          // звонок приостановлен wake word
void hold();         // wake word во время звонка: замолчать и ждать «стоп»/«отложи»
void resume();       // снова звенеть после hold()
void stopRinging();
bool snooze();       // отложить звонок: будильник на ALARM_SNOOZE_MIN, таймер на TIMER_SNOOZE_MIN

// Таймер (один)
void startTimer(uint32_t seconds);
bool cancelTimer();
int32_t timerLeft();  // секунд до звонка, −1 — таймера нет
}  // namespace Alarms
