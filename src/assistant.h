#pragma once

#include <Arduino.h>

// Конечный автомат колонки:
//
//   WAIT_WAKE ──(wake word)──▶ LISTENING ──(команда)──▶ выполнить ─┐
//       ▲                         │  ▲                            │
//       └──(5 с без команд)───────┘  └──────(снова 5 с)───────────┘
namespace Assistant {
void begin(QueueHandle_t events);
void update(uint32_t now);
const char *stateName();

// Режим сбора срабатываний (`collect on`): модель слушает и сохраняет звук
// срабатываний (`trig`), но колонка ни на что не реагирует — без сигналов,
// записи фразы, сервера и ответов; каждое событие только пишется в лог.
// Для сбора ложных срабатываний под ТВ и YouTube. После перезагрузки выключен.
void setCollect(bool on);
bool collecting();
}  // namespace Assistant
