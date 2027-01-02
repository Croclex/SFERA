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
  // Голосом не отвечает: короткий сигнал «команда принята» перед выполнением.
  // Остальным он не нужен — понятно из ответа
  bool beep = false;
};

namespace Commands {
const Command *find(const char *label);
void printAll();
// Громкость SFERA и Bluetooth-колонки вместе. setVolume — уровень
// 1…VOLUME_STEPS, changeVolume — на steps шагов; возвращают новый уровень.
// setVolume выравнивает колонку заново: громкость могли поменять на телефоне
int setVolume(int level);
int changeVolume(int steps);
// «Нет связи с вай-фай» или «Сервер не отвечает» (первый раз — и что плата
// умеет без него; brief — без этого). Возвращает длительность, мс
uint32_t sayOffline(bool brief = false);
uint32_t timerLeft();  // сказать, сколько осталось у таймера
bool sayingOffline();  // эта фраза ещё звучит
}  // namespace Commands
