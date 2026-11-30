#pragma once

#include <Arduino.h>

// Связь с сервером на MiniPC (docs/PROTOCOL.md). Все запросы выполняет
// отдельная задача, loop() не блокируется. Готовый ответ забирается poll().
namespace Backend {

enum class Kind : uint8_t {
  Phrase,  // фраза пользователя (голос или `ask`): плата выполняет намерение
  Reply,   // только проиграть ответ (погода, список будильников, напоминание)
};

struct Result {
  uint32_t gen;  // номер запроса: ответ на отменённый запрос не нужен
  Kind kind;
  bool ok;
  bool silence;     // Phrase: человек ничего не сказал
  char error[96];   // ok == false: что пошло не так
  char text[128];   // распознанный текст
  char reply[160];  // текст ответа (для лога)
  char intent[20];
  // слоты (docs/PROTOCOL.md)
  bool hasTime;
  bool all;  // alarm_cancel / reminder_cancel: «удали все»
  int hour, minute;
  char day[16];  // today / tomorrow / after_tomorrow
  int seconds;   // timer_set
  int level;     // volume_set
  char note[64];  // reminder_set: о чём напомнить
  // голос ответа: PCM 16 кГц моно в PSRAM, владелец — получатель
  int16_t *pcm;
  size_t samples;
};

void begin();

// Адрес задан и Wi-Fi подключён
bool ready();
String address();
void setAddress(const String &hostPort);  // пусто — забыть

// Асинхронные запросы. false — сервер не задан или нет Wi-Fi.
bool listen();                         // записать фразу до конца речи → /v1/utterance
bool askText(const char *text);        // /v1/text (отладка без голоса)
bool intent(const char *json);         // /v1/intent
bool say(const char *text);            // /v1/say

// Текущий запрос больше не нужен (запись прерывается, ответ выбрасывается)
void cancel();
// Идёт запись или запрос
bool busy();
// Номер последнего запроса: Result.gen меньше — ответ устарел
uint32_t generation();

// Готовый ответ. pcm в нём нужно отдать AudioOut::playBuffer или free().
bool poll(Result &out);

// `server` в мониторе: адрес и /v1/health (блокирует до 3 с)
void printStatus();
}  // namespace Backend
