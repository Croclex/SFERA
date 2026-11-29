#include "assistant.h"

#include "audio_out.h"
#include "commands.h"
#include "config.h"
#include "detector.h"
#include "led.h"
#include "log.h"

namespace {
enum class State { WaitWake, Listening };

QueueHandle_t s_events = nullptr;
State s_state = State::WaitWake;
uint32_t s_deadline = 0;

void enterListening(uint32_t now, uint32_t extraMs = 0) {
  s_state = State::Listening;
  s_deadline = now + extraMs + LISTEN_WINDOW_MS + LISTEN_GRACE_MS;
  Led::setMode(Led::Mode::Listening);
}

void enterWaitWake() {
  s_state = State::WaitWake;
  Led::setMode(Led::Mode::Idle);
}

void handle(const DetectionEvent &ev, uint32_t now) {
  const char *src = ev.simulated ? " (serial)" : "";

  // Не реагируем на собственные сигналы колонки
  if (!ev.simulated && AudioOut::isBusy()) {
    Console::printf("[ASR] '%s' %.2f проигнорировано: играет звук\n", ev.label, ev.confidence);
    return;
  }

  const bool isWake = strcmp(ev.label, WAKE_LABEL) == 0;

  if (s_state == State::WaitWake) {
    if (isWake) {
      Console::printf("[ASR] wake word '%s' %.2f%s → слушаю команду %d с\n", ev.label, ev.confidence, src,
                  LISTEN_WINDOW_MS / 1000);
      AudioOut::playWake();
      enterListening(now);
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
    return;
  }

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
  enterListening(millis(), flashMs + busyMs);
  Console::printf("[ASR] жду следующую команду %d с\n", LISTEN_WINDOW_MS / 1000);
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

  if (s_state == State::Listening && (int32_t)(now - s_deadline) >= 0) {
    Console::printf("[ASR] %d с без команд → жду wake word\n", LISTEN_WINDOW_MS / 1000);
    AudioOut::playTimeout();
    enterWaitWake();
  }
}

const char *Assistant::stateName() { return s_state == State::WaitWake ? "WAIT_WAKE" : "LISTENING"; }
