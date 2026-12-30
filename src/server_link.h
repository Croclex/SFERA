#pragma once

#include "audio_stream.h"

#include <Arduino.h>

// Связь с сервером на MiniPC (docs/PROTOCOL.md). Все запросы выполняет
// отдельная задача, loop() не блокируется. Готовый ответ забирается poll().
namespace Backend {

enum class Kind : uint8_t {
  Phrase,  // фраза пользователя (голос или `ask`): плата выполняет намерение
  Reply,   // только проиграть ответ (погода, список будильников, напоминание)
};

constexpr size_t MAX_BODY = 511;  // JSON в intent() и say(), байт

struct Result {
  uint32_t gen;  // номер запроса: ответ на отменённый запрос не нужен
  Kind kind;
  bool ok;
  bool silence;     // Phrase: человек ничего не сказал
  char error[96];   // ok == false: что пошло не так
  bool noServer;    // ok == false на просьбу человека: сервер недоступен или завис
  char text[128];   // распознанный текст
  char reply[160];  // текст ответа (для лога)
  char intent[20];
  bool ask;  // сервер задал вопрос («Когда напомнить?») и ждёт ответа
  // слоты (docs/PROTOCOL.md)
  bool hasTime;
  bool all;  // alarm_cancel / reminder_cancel: «удали все»
  int hour, minute;
  int second;    // «через N минут» — с точностью до секунды, иначе 0
  char day[16];  // today / tomorrow / after_tomorrow
  int seconds;   // timer_set
  int level;     // volume_set
  int steps;     // volume_up / volume_down: на сколько шагов
  char note[64];  // reminder_set: о чём напомнить
  char tz[48];    // часовой пояс сервера (POSIX TZ) — колонка подстраивает свои часы
  char radioPath[128];  // radio_play / radio_next: путь потока станции (/v1/radio/stream?id=…)
  char station[48];     // её название (для лога)
  // голос ответа: PCM 16 кГц моно в PSRAM, владелец — получатель. Либо pcm
  // (уже скачан целиком), либо stream (ещё скачивается, получатель — его
  // слушатель: AudioOut::playStream или freeAudio). samples — длина ответа.
  int16_t *pcm;
  AudioStream *stream;
  size_t samples;
};

// Освободить голос ответа, который не будет проигран
void freeAudio(Result &r);

void begin();

// Хоть один адрес задан и Wi-Fi подключён
bool ready();
// Домашний адрес (локальная сеть): «192.168.100.79» → http://192.168.100.79:8765
String address();
void setAddress(const String &hostPort);  // пусто — забыть
// Адрес через интернет (Tailscale Funnel): https://<узел>.<tailnet>.ts.net
String remote();
void setRemote(const String &url);  // пусто — забыть
// Ключ доступа (SFERA_KEY сервера), уходит в заголовке X-Sfera-Key
bool hasKey();
void setKey(const String &key);  // пусто — без ключа

// Асинхронные запросы. false — сервер не задан или нет Wi-Fi.
bool listen();                         // записать фразу до конца речи → /v1/utterance
bool askText(const char *text);        // /v1/text (отладка без голоса)
bool intent(const char *json);         // /v1/intent
bool say(const char *text);            // /v1/say
// Озвучить текст и сохранить в файл LittleFS (.ul, µ-law) — напоминания звучат и
// без сервера. В свободное время, разговору не мешает. false — прошлый ещё
// качается; итог — voiceSaved()
bool saveVoice(const char *text, const char *path);
enum class SaveState : uint8_t { None, Running, Done, Failed };
SaveState voiceSaved();  // Done и Failed — один раз
// Разговор закончен на плате («Отбой» узнала модель команд): сервер стирает
// память разговора для LLM. Ответа нет, текущий запрос не отменяется
bool endDialog();                      // /v1/dialog/end

// Пока объект жив, задача связи не ходит на сервер сама (опрос, голос
// напоминаний), а простаивающие соединения закрыты: TLS держит ~45 КБ ОЗУ, на
// второе такое соединение рядом памяти нет. Просьбы человека проходят. Не из
// loop(): конструктор ждёт, пока закончится начатый опрос
struct Quiet {
  explicit Quiet(uint32_t waitMs);  // сколько ждать начатый опрос, мс
  ~Quiet();
};

// Сервер прислал координаты своего города (раз в опрос)
bool takeHome(float &lat, float &lon);

// Текущий запрос больше не нужен (запись прерывается, ответ выбрасывается)
void cancel();
// Идёт запись или запрос
bool busy();
// Номер последнего запроса: Result.gen меньше — ответ устарел
uint32_t generation();

// Последняя запись фразы (listen). Записанная фраза ждёт решения Assistant
// (decide): отправить на сервер или нет — короткую команду плата выполняет
// сама, фон не отправляется.
enum class PhraseState : uint8_t {
  None,      // не было (или тишина, отмена)
  Waiting,   // запись идёт, речи ещё нет
  Speaking,  // человек говорит
  Recorded,  // фраза записана, ждёт decide()
  Sent,      // ушла на сервер
  Dropped,   // не отправлена
};
struct PhraseInfo {
  uint32_t gen;  // номер запроса listen()
  PhraseState state;
  uint32_t durMs;       // от Recorded: длина фразы (с 0,3 с до речи и 0,2 с после)
  uint32_t endMs;       // от Recorded: millis() конца записи
  uint32_t speechFrom;  // от Recorded: позиции AudioIn начала и конца речи
  uint32_t speechTo;
  // Звук короче UTT_MIN_SPEECH_MS, который запись сочла стуком, — может быть
  // короткое «Стоп». Записан после того, как стих звук самой колонки
  bool hasShort;
  uint32_t shortFrom;
  uint32_t shortTo;
};
PhraseInfo phrase();
// Решение по записанной фразе gen. Без решения за PHRASE_DECIDE_TIMEOUT_MS
// фраза уходит на сервер.
void decide(uint32_t gen, bool send);

// Готовый ответ. pcm в нём нужно отдать AudioOut::playBuffer или free().
bool poll(Result &out);

// Адреса сервера в порядке, в каком их пробовать сейчас (тот, что сработал
// последним, — первым), и ключ доступа. Для потока радио. Возвращает число адресов.
int targets(String base[2], String &key);

// Бот Telegram на сервере. Колонка опрашивает сервер (POST /v1/board) раз в
// BOARD_POLL_MS: первый опрос после включения — «Сфера на связи!» в чате.
// Сообщение в чат администратора (уходит со следующим опросом, сразу)
void report(const char *text);
// Бот попросил обновить прошивку (сбрасывается при чтении)
bool takeUpdateCommand();

// `server` в мониторе: оба адреса и их /v1/health (печатает задача связи)
void printStatus();
}  // namespace Backend
