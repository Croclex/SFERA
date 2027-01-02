#include "assistant.h"

#include <WiFi.h>

#include "aec.h"
#include "alarms.h"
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
// Команда, которую модель узнала в записываемой фразе: выполнится, если
// фраза окажется короткой (decidePhrase)
DetectionEvent s_candidate;
bool s_hasCandidate = false;
// За фразу модель узнала разные команды («дата» 0,97, потом «время» 0,94):
// так бывает на вопросах («Сколько будет девять на девять»), а у настоящей
// команды метка одна — такую фразу решает сервер
bool s_mixedCandidates = false;
// Фраза, в которой модель узнала команду, а решает сервер: неуверенное «Стоп»
// или «Отмени будильник», когда есть напоминания. Не ответит — выполнит плата
uint32_t s_checkGen = 0;
DetectionEvent s_check{};
// Фраза, по которой решение уже принято: поздние события из той же речи
// (модель узнаёт команду ~через 1 с после её конца) не нужны
uint32_t s_decidedGen = 0;
// Начать запись следующей фразы, как только освободится связь с сервером
// (отброшенная фраза ещё доделывает свой запрос)
bool s_wantPhrase = false;
// Звонок остановлен wake word, но последнюю фразу не поняли: если человек
// замолчит, звонить дальше, а не считать, что он проснулся
bool s_ringUnsure = false;
// С какого момента колонка непрерывно звучит; 0 — молчит
uint32_t s_soundSince = 0;
// Сервер задал вопрос («Когда напомнить?»): следующая фраза — ответ на него,
// его разбирает сервер. Модель слышит в «Отмена» команду «Отмени таймер»
bool s_answering = false;
// После wake word ещё ничего не сделано: промолчать, пока настраивают Wi-Fi, —
// попросить повторить пароль или адрес
bool s_onlyWake = false;
uint32_t s_wakePos = 0;  // позиция звука в этот момент

void enterListening(uint32_t now, uint32_t extraMs = 0) {
  s_state = State::Listening;
  s_deadline = now + extraMs + LISTEN_WINDOW_MS + LISTEN_GRACE_MS;
  Led::setMode(Led::Mode::Listening);
}

// После wake word что-то сказали (а не ложное срабатывание в шуме). Окна модели,
// которые задевают сам wake word, не считаем
bool spokeAfterWake() {
  const uint32_t from = s_wakePos + 5 * AUDIO_SAMPLE_RATE / 2;  // окно модели 2 с и сигнал
  return !Detector::isNoise(from, Detector::processedPos());
}

void enterWaitWake() {
  s_state = State::WaitWake;
  s_answering = false;
  s_phraseGen = 0;
  s_hasCandidate = false;
  s_mixedCandidates = false;
  Led::setMode(Led::Mode::Idle);
}

// Начать запись фразы (если сервер задан и есть Wi-Fi). Без сервера плата
// выполняет команды модели сразу, как только их узнала.
void startPhrase() {
  s_hasCandidate = false;
  s_mixedCandidates = false;
  s_wantPhrase = false;
  if (Backend::listen()) {
    s_phraseGen = Backend::generation();
    Console::printf("[ASR] говорите\n");
  } else {
    s_phraseGen = 0;
  }
}

bool phraseActive() { return s_phraseGen && s_phraseGen == Backend::generation() && Backend::busy(); }

void runCommand(const Command *cmd, const DetectionEvent &ev) {
  const char *src = ev.simulated ? " (serial)" : "";
  // Локальная команда важнее фразы для сервера: та же речь уже понята
  if (phraseActive()) Backend::cancel();
  s_phraseGen = 0;
  s_ringUnsure = false;
  s_onlyWake = false;

  // Любая распознанная после wake word команда — короткая белая вспышка
  const uint32_t flashMs = Led::flash();

  if (!cmd) {
    Console::printf("[ASR] '%s' %.2f%s — нет такой команды\n", ev.label, ev.confidence, src);
    AudioOut::playError();
    return;
  }

  Console::printf("[CMD] «%s» (%s %.2f)%s\n", cmd->phrase, cmd->label, ev.confidence, src);
  if (cmd->beep) AudioOut::playOk();
  const uint32_t gen0 = Backend::generation();
  const uint32_t busyMs = cmd->run();  // мигания команды начнутся после вспышки
  if (Portal::dictating()) {  // погода без Wi-Fi: вместо ответа — как его настроить
    enterWaitWake();
    return;
  }
  // «Стоп», «Хватит», «Отбой» — прервать звук и закончить разговор
  if (!strcmp(cmd->label, "stop")) {
    Console::printf("[ASR] конец разговора → жду wake word\n");
    // Фраза до сервера не дошла — сказать ему, что разговор окончен:
    // на свой вопрос он ответа больше не ждёт
    Backend::endDialog();
    AudioOut::playTimeout();
    enterWaitWake();
    return;
  }
  enterListening(millis(), flashMs + busyMs);
  // Следующая фраза, если команда сама не ждёт ответа сервера (погода, остаток
  // таймера): новый запрос отменил бы её, а запись начнётся после ответа
  if (Backend::generation() == gen0) s_wantPhrase = true;
  Console::printf("[ASR] жду следующую команду %d с\n", LISTEN_WINDOW_MS / 1000);
}

// Модель услышала «погоду» в короткой фразе, которая уходит на сервер: не
// ответит — плата спросит прогноз сама. Длинные не берём: там может быть другой
// город или другой вопрос
void rememberWeather(const char *label, const Backend::PhraseInfo &p) {
  if (p.durMs > LOCAL_CMD_MAX_MS || s_answering) return;
  if (!strcmp(label, "weather_now")) LocalWeather::remember(false, p.gen);
  else if (!strcmp(label, "weather_tomorrow")) LocalWeather::remember(true, p.gen);
}

// Пока колонка ждёт ответа на свой вопрос, сама она понимает только «Стоп»
bool localAllowed(const char *label) { return !s_answering || !strcmp(label, "stop"); }

// Записанная фраза: выполнить на плате, отправить на сервер или выбросить.
// Решаем, когда модель просмотрела фразу целиком (событие о команде приходит
// позже конца речи).
//   модель не узнала команду и слышит фон  → никуда
//   длиннее команды                        → сервер
//   модель узнала команду                  → плата (погода — сервер: поймёт город;
//                                            неуверенное «Стоп» и «Отмени будильник»
//                                            при напоминаниях — тоже сервер)
//   не узнана, но речь                     → сервер
void decidePhrase() {
  if (!s_phraseGen || s_decidedGen == s_phraseGen) return;
  const Backend::PhraseInfo p = Backend::phrase();
  if (p.gen != s_phraseGen) return;
  // Детектор речи сбросил звук как слишком короткий и ждёт дальше, а модель
  // уверенно узнала в нём команду — не ждать конца окна записи
  if (p.state == Backend::PhraseState::Waiting && s_hasCandidate &&
      s_candidate.confidence >= LOCAL_FALLBACK_CONF && localAllowed(s_candidate.label) &&
      (int32_t)(Detector::processedPos() - s_candidate.pos) >= (int32_t)(PHRASE_SEEN_MS * AUDIO_SAMPLE_RATE / 1000)) {
    const DetectionEvent cand = s_candidate;
    s_hasCandidate = false;
    s_decidedGen = p.gen;
    Console::printf("[ASR] фраза короче детектора речи, модель узнала '%s' → плата\n", cand.label);
    runCommand(Commands::find(cand.label), cand);  // отменит запись
    return;
  }
  if (p.state != Backend::PhraseState::Recorded) return;
  const bool seen = (int32_t)(Detector::processedPos() - p.speechTo) >=
                    (int32_t)(PHRASE_SEEN_MS * AUDIO_SAMPLE_RATE / 1000);
  if (!seen && (int32_t)(millis() - p.endMs) < PHRASE_SEEN_TIMEOUT_MS) return;

  s_decidedGen = p.gen;
  const float sec = p.durMs / 1000.0f;
  // Команда относится к фразе, если окно модели закончилось после начала речи
  const bool hasCmd = s_hasCandidate && (int32_t)(s_candidate.pos - p.speechFrom) > 0;
  const DetectionEvent cand = s_candidate;
  const bool mixed = s_mixedCandidates;
  s_hasCandidate = false;
  s_mixedCandidates = false;
  const Command *cmd = hasCmd ? Commands::find(cand.label) : nullptr;

  if (!cmd && Detector::isNoise(p.speechFrom, p.speechTo)) {
    Console::printf("[ASR] фраза %.1f с — фон, а не речь → не отправляю\n", sec);
    Backend::decide(p.gen, false);
    s_wantPhrase = true;  // окно ожидания продолжается — слушаем дальше
    return;
  }
  if (!localAllowed(cand.label) || (s_answering && !cmd)) {
    Console::printf("[ASR] фраза %.1f с — ответ на вопрос колонки → сервер\n", sec);
    Backend::decide(p.gen, true);
    return;
  }
  if (p.durMs > LOCAL_CMD_MAX_MS) {
    Console::printf("[ASR] фраза %.1f с — длиннее команды → сервер\n", sec);
    Backend::decide(p.gen, true);
    return;
  }
  if (cmd && mixed) {
    Console::printf("[ASR] фраза %.1f с — модель слышит разные команды (лучшая '%s' %.2f) → сервер\n", sec,
                    cand.label, cand.confidence);
    Backend::decide(p.gen, true);
    return;
  }
  if (cmd && cmd->viaServer) {
    Console::printf("[ASR] фраза %.1f с — «%s» → сервер (поймёт город и день)\n", sec, cmd->phrase);
    rememberWeather(cand.label, p);
    Backend::decide(p.gen, true);
    return;
  }
  // Во время звонка не ждём: «Стоп» выключает его сразу
  if (cmd && !strcmp(cand.label, "stop") && cand.confidence < STOP_LOCAL_CONF && !Alarms::ringing()) {
    Console::printf("[ASR] фраза %.1f с — неуверенное «Стоп» %.2f → сервер\n", sec, cand.confidence);
    s_checkGen = p.gen;
    s_check = cand;
    Backend::decide(p.gen, true);
    return;
  }
  // «Отмени напоминание» модель принимает за «Отмени будильник» (0,88 и 0,97)
  if (cmd && !strcmp(cand.label, "cancel_alarm") && Alarms::reminders() && !Alarms::ringing()) {
    Console::printf("[ASR] фраза %.1f с — «%s» %.2f, но есть напоминания → сервер\n", sec, cmd->phrase, cand.confidence);
    s_checkGen = p.gen;
    s_check = cand;
    Backend::decide(p.gen, true);
    return;
  }
  if (cmd) {
    Console::printf("[ASR] фраза %.1f с — команда '%s' → плата, на сервер не отправляю\n", sec, cand.label);
    Backend::decide(p.gen, false);
    runCommand(cmd, cand);
    return;
  }
  Console::printf("[ASR] фраза %.1f с — команда не узнана → сервер\n", sec);
  Backend::decide(p.gen, true);
}

// Команды, которые во время звонка работают без wake word
bool isRingCommand(const char *label) {
  return !strcmp(label, "stop") || !strcmp(label, "snooze") || !strcmp(label, "cancel_alarm") ||
         !strcmp(label, "cancel_timer");
}

void handle(const DetectionEvent &ev, uint32_t now) {
  const char *src = ev.simulated ? " (serial)" : "";

  const bool isWake = strcmp(ev.label, WAKE_LABEL) == 0;

  // Скачивается прошивка — после неё перезагрузка, слушать нечего
  if (Ota::installing()) {
    Console::printf("[ASR] '%s' проигнорировано: обновляется прошивка\n", ev.label);
    return;
  }

  // Во время звонка «Стоп»/«Отбой», «Отложи», «Отмени будильник/таймер» —
  // сразу, без wake word и даже поверх писка звонка. Иначе в ожидании wake
  // word команды отбрасываются, а сонный человек говорит просто «Стоп».
  if (Alarms::ringing() && isRingCommand(ev.label)) {
    Console::printf("[ASR] '%s' %.2f%s во время звонка → выполняю без wake word\n", ev.label, ev.confidence, src);
    runCommand(Commands::find(ev.label), ev);
    return;
  }

  // Колонка говорит, а подавление эха включено: её можно перебить. «Стоп» —
  // замолчать и закончить разговор, wake word — оборвать ответ и слушать.
  // Только эти две: живая проверка с AEC — «Стоп» поверх ответа узнан 7 из 8,
  // но собственный голос изредка похож на другие команды (было «bt_on» 0,82),
  // а лишний «Стоп» безобиден. Без AEC модель поверх своего голоса не слышит
  // ничего (0 из 8) — тогда всё как раньше
  if (!ev.simulated && AudioOut::isBusy() && Aec::enabled() && !Alarms::ringing()) {
    // Диктовку пароля «Стоп» не прерывает: живая проверка — на «Пароль от сети
    // Сфера сетап» модель услышала «Стоп» 1,00 в голосе самой колонки, и пароль
    // оборвался. То же с «Сервер не отвечает. Без него я могу…» («Стоп» 0,86).
    // Перебить можно словами «Привет, Сфера»
    const bool early = s_soundSince && now - s_soundSince < INTERRUPT_AFTER_MS;
    if (!strcmp(ev.label, "stop") && !early && !Portal::dictating() && !Commands::sayingOffline()) {
      Console::printf("[ASR] «Стоп» %.2f поверх звука колонки → замолкаю\n", ev.confidence);
      runCommand(Commands::find(ev.label), ev);
      return;
    }
    if (isWake && !(early && s_state == State::Listening && !Radio::playing())) {
      Console::printf("[ASR] wake word %.2f поверх звука колонки → обрываю ответ, слушаю команду %d с\n",
                      ev.confidence, LISTEN_WINDOW_MS / 1000);
      if (phraseActive()) Backend::cancel();
      s_phraseGen = 0;
      const bool setup = Portal::dictating();
      AudioOut::stop();
      AudioOut::playWake();
      enterListening(now);
      if (setup) {  // промолчат — диктовка начнётся заново (update)
        s_onlyWake = true;
        s_wakePos = Detector::processedPos();
      }
      startPhrase();
      return;
    }
  }

  // Не реагируем на собственные сигналы колонки. Кроме wake word во время
  // звонка и радио: они играют почти без пауз, и иначе их не остановить.
  // Команды без wake word во время радио не принимаются — их говорит диктор
  if (!ev.simulated && AudioOut::isBusy() && !(isWake && (Alarms::ringing() || Radio::playing()))) {
    Console::printf("[ASR] '%s' %.2f проигнорировано: играет звук\n", ev.label, ev.confidence);
    return;
  }

  // Wake word во время звонка (в любом состоянии): звонок замолкает, колонка
  // ждёт «стоп», «отбой» или «отложи».
  // Если ничего не сказать, звонок выключится вместе с окном ожидания.
  if (isWake && Alarms::ringing()) {
    Console::printf("[ASR] wake word во время звонка → пауза, жду «стоп» или «отложи»\n");
    if (phraseActive()) Backend::cancel();
    Alarms::hold();
    s_ringUnsure = false;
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
      s_onlyWake = true;
      s_wakePos = Detector::processedPos();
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

  const Command *cmd = Commands::find(ev.label);
  if (!ev.simulated) {
    const Backend::PhraseInfo p = Backend::phrase();
    if (s_phraseGen && p.gen == s_phraseGen) {
      // Запись идёт, а речи нет: модель узнала команду в хвосте собственного
      // ответа колонки (окно модели 2 с захватывает звук до начала записи)
      if (p.state == Backend::PhraseState::Waiting) {
        // Но если в окне модели есть звук, который запись отбросила как слишком
        // короткий, это слово человека: живая проверка — «Стоп» 0,99, громких
        // кадров 0,1 с. Уверенную команду выполнит decidePhrase
        const bool shortWord = p.hasShort && (int32_t)(ev.pos - p.shortFrom) > 0 &&
                               (int32_t)(ev.pos - p.shortTo) < (int32_t)(2 * AUDIO_SAMPLE_RATE);
        if (shortWord && cmd && ev.confidence >= LOCAL_FALLBACK_CONF && localAllowed(ev.label)) {
          s_candidate = ev;
          s_hasCandidate = true;
          Console::printf("[ASR] '%s' %.2f — короткое слово\n", ev.label, ev.confidence);
          return;
        }
        if (shortWord) {
          Console::printf("[ASR] '%s' %.2f пропущено: звук слишком короткий, а уверенности мало\n", ev.label,
                          ev.confidence);
          return;
        }
        Console::printf("[ASR] '%s' %.2f пропущено: речи не слышно — это хвост ответа колонки\n", ev.label,
                        ev.confidence);
        return;
      }
      // Фраза ушла на сервер, ответ ещё готовится: человек ждёт ответа, а
      // модель в тишине и шуме иногда слышит «стоп» — не отменять запрос
      if (p.state == Backend::PhraseState::Sent && phraseActive()) {
        Console::printf("[ASR] '%s' %.2f пропущено: жду ответа сервера\n", ev.label, ev.confidence);
        rememberWeather(ev.label, p);
        return;
      }
      // Фраза ещё пишется или ждёт решения: команда — кандидат
      if (p.state == Backend::PhraseState::Speaking || p.state == Backend::PhraseState::Recorded) {
        if (cmd && s_hasCandidate && strcmp(ev.label, s_candidate.label) != 0) s_mixedCandidates = true;
        if (cmd && (!s_hasCandidate || ev.confidence > s_candidate.confidence)) {
          s_candidate = ev;
          s_hasCandidate = true;
        }
        Console::printf("[ASR] '%s' %.2f — решу в конце фразы\n", ev.label, ev.confidence);
        return;
      }
    }
    // Запись ещё не началась (связь занята другим запросом), и в тишине модель
    // услышала «Стоп»: останавливать нечего, а разговор оборвался бы молча
    if (phraseActive() && p.gen != s_phraseGen && !strcmp(ev.label, "stop") && !Alarms::ringing()) {
      Console::printf("[ASR] 'stop' %.2f пропущено: запись фразы ещё не началась\n", ev.confidence);
      return;
    }
    // Сервер есть, а фраза не пишется (запись кончилась тишиной, колонка ждёт
    // ответа на команду): решать по команде не по чему — без записи фразы
    // команды выполняются, только когда сервера нет. Иначе после ложного
    // wake word на фоне ТВ колонка выполняла «погоду», услышанную в передаче.
    if (Backend::ready() && !s_phraseGen) {
      Console::printf("[ASR] '%s' %.2f пропущено: фраза не записывается\n", ev.label, ev.confidence);
      return;
    }
    // Поздний отголосок фразы, по которой уже решили (окно модели ещё
    // задевает её речь)
    if (s_decidedGen && p.gen == s_decidedGen &&
        (int32_t)(ev.pos - p.speechTo) < (int32_t)(2 * AUDIO_SAMPLE_RATE)) {
      Console::printf("[ASR] '%s' %.2f пропущено: по этой фразе уже решено\n", ev.label, ev.confidence);
      return;
    }
  }

  runCommand(cmd, ev);
}

// --- Ответ сервера ---------------------------------------------------------------

// Выполняет намерение. Возвращает false, если вместо ответа сервера плата
// уже ответила сама (например, отменять нечего).
bool apply(const Backend::Result &r) {
  const char *i = r.intent;
  if (!strcmp(i, "alarm_set") || !strcmp(i, "reminder_set")) {
    const bool reminder = i[0] == 'r';
    if (!Alarms::add(r.hour, r.minute, r.day, reminder ? (r.note[0] ? r.note : "напоминание") : nullptr,
                     r.second)) {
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
    // Одно, без времени: назвать, какое отменено
    if (reminder && !r.all && !r.hasTime) {
      String note;
      if (Alarms::removeReminder(note)) {
        const String say = note == "напоминание" ? String("Отменила напоминание.") : "Отменила напоминание: " + note + ".";
        if (!Backend::say(say.c_str())) AudioOut::playOk();
      } else if (!Backend::say("Напоминаний нет.")) {
        AudioOut::playError();
      }
      return false;
    }
    const bool done = r.all       ? Alarms::clear(which) > 0
                      : r.hasTime ? Alarms::removeAt(r.hour, r.minute, which) > 0
                                  : Alarms::removeNext(which);
    if (!done) {
      // «Будильников нет»; своего фрагмента для напоминаний нет — голосом сервера
      if (reminder) {
        if (!Backend::say(r.all ? "Напоминаний нет." : "На это время напоминаний нет.")) AudioOut::playError();
      }
      else Voice::say("no_alarm");
      return false;
    }
    return true;
  }
  if (!strcmp(i, "alarm_snooze")) {
    // Ответ сервера — про будильник («разбужу через десять минут»)
    const bool timer = Alarms::ringingTimer();
    if (!Alarms::snooze()) {
      Voice::say("no_alarm_ringing");
      return false;
    }
    if (timer) {
      if (!Backend::say("Таймер ещё на пять минут.")) AudioOut::playOk();
      return false;
    }
    return true;
  }
  // «Выключи радио»; «Отбой», «Стоп» — тоже (кроме звонка: им выключают его)
  if (!strcmp(i, "radio_stop") || (!strcmp(i, "bye") && !Alarms::ringing())) Radio::stop();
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
  // Так же: таймер и напоминания знает только плата
  if (!strcmp(i, "left") || !strcmp(i, "reminder_left")) {
    Backend::intent(Alarms::leftJson(i).c_str());
    return true;
  }
  if (!strcmp(i, "reminder_list")) {
    Backend::intent(Alarms::remindersJson().c_str());
    return true;
  }
  if (!strcmp(i, "timer_left")) {
    Commands::timerLeft();
    return false;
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
  // «Громче», «ещё тише, тише» — на steps шагов
  if (!strcmp(i, "volume_up") || !strcmp(i, "volume_down")) {
    const int steps = constrain(r.steps, 1, VOLUME_STEPS);
    const int was = Settings::volume();
    const int now = Commands::changeVolume(i[7] == 'u' ? steps : -steps);
    Console::printf("[VOL] громкость %d/%d (было %d)\n", now, VOLUME_STEPS, was);
    return true;  // ответ сервера «Сделала громче» — уже на новой громкости
  }
  // «Пауза», «Продолжи», «Нажми плей» — одна и та же кнопка PLAY колонки. Играет
  // ли музыка, плата не знает: «Пауза» на паузе её включит
  if (!strncmp(i, "music_", 6) && strcmp(i, "music_play")) {
    if (!strcmp(i, "music_pause") && (Radio::playing() || Radio::paused())) {
      Radio::stop();
      if (!Backend::say("Выключила радио.")) AudioOut::playOk();
      return false;
    }
    if (!BtSpeaker::isOn()) {
      Console::printf("[BT] колонка выключена — PLAY не нажимаю\n");
      if (!Backend::say("Блютуз колонка выключена.")) AudioOut::playError();
      return false;
    }
    if (!BtSpeaker::press(BtSpeaker::Button::Play, BT_PLAY_PRESS_MS)) {
      AudioOut::playError();
      return false;
    }
    return true;
  }
  if (!strcmp(i, "volume_set") && r.level >= 1 && r.level <= VOLUME_VOICE_STEPS) {
    const int now = Commands::setVolume(Settings::volumeFromTen(r.level));
    Console::printf("[VOL] громкость %d/%d (сказано %d из %d)\n", now, VOLUME_STEPS, r.level, VOLUME_VOICE_STEPS);
  }
  return true;  // погода, время, ответ LLM, «не поняла» — только голос
}

void handleResult(Backend::Result &r, uint32_t now) {
  const bool mine = r.kind == Backend::Kind::Phrase && r.gen == s_phraseGen;
  if (r.gen != Backend::generation()) {  // устарел: был запрос новее
    Backend::freeAudio(r);
    return;
  }
  if (r.kind == Backend::Kind::Reply && Alarms::reminderReply(r.gen, r.ok) && !r.ok) {
    Backend::freeAudio(r);
    return;  // вместо голоса — звонок
  }
  if (mine) s_phraseGen = 0;
  if (mine && r.ok) s_onlyWake = false;
  if (mine) s_answering = r.ok && r.ask;
  if (mine) s_ringUnsure = r.ok ? !strcmp(r.intent, "none") : !r.silence;

  if (!r.ok) {
    Backend::freeAudio(r);
    if (r.silence) {
      // Детектор речи не набрал 0,3 с громкого звука (короткое тихое «Тише»),
      // а модель команду в этой записи узнала — выполняем её
      if (mine && s_hasCandidate && s_candidate.confidence >= LOCAL_FALLBACK_CONF && localAllowed(s_candidate.label)) {
        const DetectionEvent cand = s_candidate;
        s_hasCandidate = false;
        Console::printf("[ASR] фраза не записана, но модель узнала '%s' → плата\n", cand.label);
        runCommand(Commands::find(cand.label), cand);
        return;
      }
      Console::printf("[ASR] фразы не было\n");
      return;  // окно ожидания закончится само
    }
    Console::printf("[SRV] ошибка: %s\n", r.error);
    // Во время звонка — только гудок: звонок после непонятой фразы продолжится
    if (!r.noServer || Alarms::ringing()) {
      AudioOut::playError();
      return;
    }
    // Проверить «Стоп» не у кого — верим модели
    if (mine && s_checkGen && s_checkGen == r.gen) {
      s_checkGen = 0;
      const Command *cmd = Commands::find(s_check.label);
      Console::printf("[ASR] сервер не ответил → «%s» выполняет плата\n", cmd->phrase);
      runCommand(cmd, s_check);
      return;
    }
    // Дальше не слушаем: под телевизор колонка повторяла бы это без конца.
    // Погоду для своего города плата узнает и без сервера
    if (!LocalWeather::recall(r.gen)) Commands::sayOffline();
    enterWaitWake();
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

  // «Включи радио Маяк»: станция заиграет после ответа «Включаю радио Маяк»
  // (поток встанет в очередь звука за ним). Не нашлась — пути нет, только ответ
  const bool radioOn = r.kind == Backend::Kind::Phrase && r.radioPath[0] &&
                       (!strcmp(r.intent, "radio_play") || !strcmp(r.intent, "radio_next"));
  if (radioOn) Radio::play(r.radioPath, r.station);

  // Музыка заиграла — тоже конец разговора: иначе песня ушла бы на сервер как фраза
  const bool musicOn = r.kind == Backend::Kind::Phrase && speak &&
                       (!strcmp(r.intent, "music_resume") || !strcmp(r.intent, "music_button"));

  // «Отбой», «всё, спасибо» — прощание и конец разговора: больше не слушаем
  // «Обнови прошивку» — тоже: дальше колонка говорит сама и, возможно,
  // перезагрузится. Радио — тоже конец разговора: дальше оно играет
  if (!strcmp(r.intent, "bye") || !strcmp(r.intent, "update_check") || radioOn || musicOn) {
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

namespace {
bool s_collect = false;
}

void Assistant::setCollect(bool on) {
  s_collect = on;
  if (on) {
    if (phraseActive()) Backend::cancel();
    Radio::stop();
    AudioOut::stop();
    enterWaitWake();
  }
}

bool Assistant::collecting() { return s_collect; }

void Assistant::update(uint32_t now) {
  if (!AudioOut::isBusy()) s_soundSince = 0;
  else if (!s_soundSince) s_soundSince = now ? now : 1;

  DetectionEvent ev;
  while (xQueueReceive(s_events, &ev, 0) == pdTRUE) {
    if (s_collect && !ev.simulated) {
      Console::printf("[COLLECT] '%s' %.2f\n", ev.label, ev.confidence);
      continue;
    }
    handle(ev, now);
  }

  Backend::Result r;
  while (Backend::poll(r)) handleResult(r, now);

  // Радио не встаёт на паузу: пока колонка слушает (после wake word, после
  // ответа — продолжение разговора) или звенит, оно играет тише и глуше, а
  // через LISTEN_WINDOW_MS молчания возвращается к обычному звуку
  AudioOut::duck(s_state == State::Listening || Alarms::ringing());

  // Радио на паузе, а разговор кончился и колонка молчит — продолжить
  if (s_state == State::WaitWake && Radio::paused() && !s_collect && !Alarms::ringing() && !Ota::installing() &&
      !Aec::calibrating() &&
      !AudioOut::isBusy() && !Backend::busy()) {
    Radio::resume();
  }

  // Фраза записана: плата, сервер или никуда
  if (s_state == State::Listening) decidePhrase();
  if (s_state == State::Listening && s_wantPhrase && !Backend::busy()) startPhrase();

  // Звонок начался посреди разговора или продолжается после команды: разговор
  // закончить, иначе колонка записывала бы свой писк, а через 5 с молчания
  // выключила бы звонок. «Стоп» и «Отложи» работают и без wake word. Уже
  // сказанную фразу и ответ на неё — дождаться
  if (s_state == State::Listening && Alarms::ringing() && !Alarms::held()) {
    const Backend::PhraseState st = Backend::phrase().state;
    const bool said = phraseActive() && (st == Backend::PhraseState::Recorded || st == Backend::PhraseState::Sent);
    if (!said) {
      if (phraseActive()) Backend::cancel();
      Console::printf("[ASR] звонок → жду «стоп» или «отложи»\n");
      enterWaitWake();
      return;
    }
  }

  // Пока пишется фраза или сервер думает, окно не закрываем
  if (s_state == State::Listening && phraseActive()) {
    s_deadline = max<int32_t>(s_deadline - now, LISTEN_GRACE_MS) + now;
    return;
  }
  if (s_state == State::Listening && (int32_t)(now - s_deadline) >= 0) {
    Console::printf("[ASR] %d с без команд → жду wake word\n", LISTEN_WINDOW_MS / 1000);
    if (Alarms::held() && s_ringUnsure) {
      Alarms::resume();
    } else if (s_onlyWake && !Alarms::ringing() && WiFi.status() != WL_CONNECTED && spokeAfterWake()) {
      // Без Wi-Fi фразы не пишутся: команду модель узнала бы сама
      Console::printf("[NET] фразу не разобрать: нет Wi-Fi\n");
      Commands::sayOffline();
    } else if (s_onlyWake && !Alarms::ringing() && Portal::repeatHint()) {
      Console::printf("[SETUP] повторяю подсказку для настройки\n");
    } else {
      // Разбудили во время звонка и ничего не сказали — человек проснулся
      Alarms::stopRinging();
      AudioOut::playTimeout();
    }
    enterWaitWake();
  }
}

const char *Assistant::stateName() { return s_state == State::WaitWake ? "WAIT_WAKE" : "LISTENING"; }
