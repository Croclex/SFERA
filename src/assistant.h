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
}  // namespace Assistant
