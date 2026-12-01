#include "assistant.h"

#include "alarms.h"
#include "audio_out.h"
#include "commands.h"
#include "config.h"
#include "detector.h"
#include "led.h"
#include "log.h"
#include "ota.h"
#include "server_link.h"
#include "settings.h"
#include "voice.h"
#include "wall_clock.h"

namespace {
enum class State { WaitWake, Listening };

QueueHandle_t s_events = nullptr;
State s_state = State::WaitWake;
uint32_t s_deadline = 0;
// Запись фразы для сервера идёт в этом сеансе (после wake word или
// переспроса сервера). Номер запроса — чтобы узнать свой ответ.
uint32_t s_phraseGen = 0;

void enterListening(uint32_t now, uint32_t extraMs = 0) {
  s_state = State::Listening;
  s_deadline = now + extraMs + LISTEN_WINDOW_MS + LISTEN_GRACE_MS;
  Led::setMode(Led::Mode::Listening);
}

void enterWaitWake() {
  s_state = State::WaitWake;
  s_phraseGen = 0;
  Led::setMode(Led::Mode::Idle);
}

// Начать запись фразы для сервера (если он задан и есть Wi-Fi)
void startPhrase() {
  if (Backend::listen()) {
    s_phraseGen = Backend::generation();
    Console::printf("[ASR] говорите — фраза уйдёт на сервер\n");
  } else {
    s_phraseGen = 0;
  }
}

bool phraseActive() { return s_phraseGen && s_phraseGen == Backend::generation() && Backend::busy(); }

void handle(const DetectionEvent &ev, uint32_t now) {
  const char *src = ev.simulated ? " (serial)" : "";

  const bool isWake = strcmp(ev.label, WAKE_LABEL) == 0;

  // Скачивается прошивка — после неё перезагрузка, слушать нечего
  if (Ota::installing()) {
    Console::printf("[ASR] '%s' проигнорировано: обновляется прошивка\n", ev.label);
    return;
  }

  // Не реагируем на собственные сигналы колонки. Кроме wake word во время
  // звонка: звонок играет почти без пауз, и иначе его не остановить
  if (!ev.simulated && AudioOut::isBusy() && !(isWake && Alarms::ringing())) {
    Console::printf("[ASR] '%s' %.2f проигнорировано: играет звук\n", ev.label, ev.confidence);
    return;
  }

  // Wake word во время звонка (в любом состоянии): звонок замолкает, колонка
  // ждёт «стоп», «отбой» или «отложи» — их пока распознаёт только сервер.
  // Если ничего не сказать, звонок выключится вместе с окном ожидания.
  if (isWake && Alarms::ringing()) {
    Console::printf("[ASR] wake word во время звонка → пауза, жду «стоп» или «отложи»\n");
    if (phraseActive()) Backend::cancel();
    Alarms::hold();
    AudioOut::stop();
    AudioOut::playWake();
    enterListening(now);
    startPhrase();
    return;
  }

  if (s_state == State::WaitWake) {
    if (isWake) {
      Console::printf("[ASR] wake word '%s' %.2f%s → слушаю команду %d с\n", ev.label, ev.confidence, src,
                      LISTEN_WINDOW_MS / 1000);
      AudioOut::playWake();
      enterListening(now);
      startPhrase();
    } else {
      Console::printf("[ASR] '%s' %.2f%s проигнорировано: сначала wake word\n", ev.label, ev.confidence, src);
    }
    return;
  }

  // State::Listening
  if (isWake) {
    // Без звука: на фоне (ТВ, разговор) wake word иногда срабатывает ложно,
    // а колонка и так уже слушает — просто продлеваем окно.
    Console::printf("[ASR] повторный wake word %.2f%s → жду команду ещё %d с (без сигнала)\n", ev.confidence, src,
                    LISTEN_WINDOW_MS / 1000);
    enterListening(now);
    // Запись могла уже закончиться тишиной — тогда слушаем заново
    if (!phraseActive() && !Alarms::ringing()) startPhrase();
    return;
  }

  // Локальная команда важнее фразы для сервера: та же речь уже понята
  if (phraseActive()) {
    Console::printf("[ASR] локальная команда — фраза на сервер не нужна\n");
    Backend::cancel();
  }
  s_phraseGen = 0;

  // Любая распознанная после wake word команда — короткая белая вспышка
  const uint32_t flashMs = Led::flash();

  const Command *cmd = Commands::find(ev.label);
  if (!cmd) {
    Console::printf("[ASR] '%s' %.2f%s — нет такой команды\n", ev.label, ev.confidence, src);
    AudioOut::playError();
    return;
  }

  Console::printf("[CMD] «%s» (%s %.2f)%s\n", cmd->phrase, cmd->label, ev.confidence, src);
  AudioOut::playOk();
  const uint32_t busyMs = cmd->run();  // мигания команды начнутся после вспышки
  // «Стоп», «Хватит», «Отбой» — прервать звук и закончить разговор
  if (!strcmp(cmd->label, "stop")) {
    Console::printf("[ASR] конец разговора → жду wake word\n");
    AudioOut::playTimeout();
    enterWaitWake();
    return;
  }
  enterListening(millis(), flashMs + busyMs);
  // Следующая фраза — тоже на сервер, если команда сама не ждёт от него
  // ответа (погода): новый запрос отменил бы её
  if (!Backend::busy()) startPhrase();
  Console::printf("[ASR] жду следующую команду %d с\n", LISTEN_WINDOW_MS / 1000);
}

// --- Ответ сервера ---------------------------------------------------------------

// Выполняет намерение. Возвращает false, если вместо ответа сервера плата
// уже ответила сама (например, отменять нечего).
bool apply(const Backend::Result &r) {
  const char *i = r.intent;
  if (!strcmp(i, "alarm_set") || !strcmp(i, "reminder_set")) {
    const bool reminder = i[0] == 'r';
    if (!Alarms::add(r.hour, r.minute, r.day, reminder ? (r.note[0] ? r.note : "напоминание") : nullptr)) {
      Voice::say("no_time");
      return false;
    }
    return true;
  }
  if (!strcmp(i, "alarm_cancel") || !strcmp(i, "reminder_cancel")) {
    const bool reminder = i[0] == 'r';
    const Alarms::Which which = reminder ? Alarms::Which::Reminder : Alarms::Which::Alarm;
    if (!reminder && Alarms::ringing() && !r.all && !r.hasTime) {
      Alarms::stopRinging();
      return true;
    }
    const bool done = r.all       ? Alarms::clear(which) > 0
                      : r.hasTime ? Alarms::removeAt(r.hour, r.minute, which) > 0
                                  : Alarms::removeNext(which);
    if (!done) {
      // «Будильников нет»; своего фрагмента для напоминаний нет — сигнал ошибки
      if (reminder) AudioOut::playError();
      else Voice::say("no_alarm");
      return false;
    }
    return true;
  }
  if (!strcmp(i, "alarm_snooze")) {
    if (!Alarms::snooze()) {
      Voice::say("no_alarm_ringing");
      return false;
    }
    return true;
  }
  // «Стоп», «Отбой», «Выключи» во время звонка — выключить его
  if (!strcmp(i, "bye") && Alarms::ringing()) {
    Alarms::stopRinging();
    return true;
  }
  if (!strcmp(i, "update_check")) {
    // Результат плата скажет сама (Backend::say), когда сходит на GitHub
    if (!Ota::check(Ota::Source::Voice)) {
      Backend::say("Сейчас не получится проверить обновления.");
      return false;
    }
    return true;
  }
  if (!strcmp(i, "alarm_list")) {
    // Сервер не знает будильников платы: шлём список, ответ придёт отдельно
    Backend::intent(Alarms::listJson().c_str());
    return true;
  }
  if (!strcmp(i, "timer_set")) {
    if (r.seconds > 0) Alarms::startTimer(r.seconds);
    return true;
  }
  if (!strcmp(i, "timer_cancel")) {
    if (!Alarms::cancelTimer()) {
      Voice::say("no_timer");
      return false;
    }
    return true;
  }
  if (!strcmp(i, "volume_set") && r.level >= 1 && r.level <= VOLUME_STEPS) {
    Settings::setVolume(r.level);
    AudioOut::setVolume(r.level);
    Console::printf("[VOL] громкость %d/%d\n", r.level, VOLUME_STEPS);
  }
  return true;  // погода, время, ответ LLM, «не поняла» — только голос
}

void handleResult(Backend::Result &r, uint32_t now) {
  const bool mine = r.kind == Backend::Kind::Phrase && r.gen == s_phraseGen;
  if (r.gen != Backend::generation()) {  // устарел: был запрос новее
    Backend::freeAudio(r);
    return;
  }
  if (mine) s_phraseGen = 0;

  if (!r.ok) {
    Backend::freeAudio(r);
    if (r.silence) {
      Console::printf("[ASR] фразы не было\n");
      return;  // окно ожидания закончится само
    }
    Console::printf("[SRV] ошибка: %s\n", r.error);
    AudioOut::playError();
    return;
  }

  // Часовой пояс задаётся на сервере (страница /settings): часы платы и
  // будильники должны считать время так же
  if (r.tz[0] && Settings::timezone() != r.tz) {
    Console::printf("[NET] часовой пояс от сервера: %s (был %s)\n", r.tz, Settings::timezone().c_str());
    WallClock::setTimezone(r.tz);
  }

  uint32_t ms = 0;
  bool speak = true;
  if (r.kind == Backend::Kind::Phrase) {
    Led::flash();
    speak = apply(r);
  }
  if (speak && (r.pcm || r.stream)) {
    ms = r.samples * 1000 / AUDIO_SAMPLE_RATE;
    if (r.stream) AudioOut::playStream(r.stream);
    else AudioOut::playBuffer(r.pcm, r.samples);
  } else {
    Backend::freeAudio(r);
  }

  // «Отбой», «всё, спасибо» — прощание и конец разговора: больше не слушаем
  // «Обнови прошивку» — тоже: дальше колонка говорит сама и, возможно,
  // перезагрузится
  if (!strcmp(r.intent, "bye") || !strcmp(r.intent, "update_check")) {
    Console::printf("[ASR] конец разговора → жду wake word\n");
    enterWaitWake();
    return;
  }

  // Продолжение разговора: после ответа колонка снова слушает (светодиод
  // показывает ожидание), следующая фраза тоже уходит на сервер. Запись
  // начнётся, когда ответ доиграет. Если сервер ещё занят (плата отправила
  // список будильников), слушать начнём после его ответа.
  if (mine || s_state == State::Listening) {
    enterListening(now, ms);
    if (!Backend::busy()) startPhrase();
  }
}
}  // namespace

void Assistant::begin(QueueHandle_t events) {
  s_events = events;
  enterWaitWake();
  Console::printf("[ASR] жду wake word '%s'\n", WAKE_LABEL);
}

void Assistant::update(uint32_t now) {
  DetectionEvent ev;
  while (xQueueReceive(s_events, &ev, 0) == pdTRUE) {
    handle(ev, now);
  }

  Backend::Result r;
  while (Backend::poll(r)) handleResult(r, now);

  // Пока пишется фраза или сервер думает, окно не закрываем
  if (s_state == State::Listening && phraseActive()) {
    s_deadline = max<int32_t>(s_deadline - now, LISTEN_GRACE_MS) + now;
    return;
  }
  if (s_state == State::Listening && (int32_t)(now - s_deadline) >= 0) {
    Console::printf("[ASR] %d с без команд → жду wake word\n", LISTEN_WINDOW_MS / 1000);
    // Разбудили во время звонка и ничего не сказали — человек проснулся
    Alarms::stopRinging();
    AudioOut::playTimeout();
    enterWaitWake();
  }
}

const char *Assistant::stateName() { return s_state == State::WaitWake ? "WAIT_WAKE" : "LISTENING"; }
