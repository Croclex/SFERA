#pragma once

#include <Arduino.h>

// Голосовая команда.
//   label  — имя класса в модели Edge Impulse (латиница, как в датасете)
//   phrase — что нужно сказать (для справки и логов)
//   run    — обработчик. Не должен надолго блокировать: длинные действия
//            запускайте асинхронно. Возвращает, сколько мс ещё длится
//            действие: окно ожидания следующей команды (5 с) отсчитывается
//            после него.
struct Command {
  const char *label;
  const char *phrase;
  uint32_t (*run)();
  // Ответ всё равно даёт сервер (погода): фраза уходит на сервер целиком,
  // он поймёт и город, и день
  bool viaServer = false;
};

namespace Commands {
const Command *find(const char *label);
void printAll();
}  // namespace Commands
