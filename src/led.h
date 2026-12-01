#pragma once

#include <Arduino.h>

// Встроенный RGB-светодиод: показывает состояние колонки и выполняет
// мигания по командам. begin() запускает задачу, которая каждые 10 мс
// вызывает update(), поэтому из loop() его вызывать не нужно.
namespace Led {
enum class Mode {
  Idle,       // ждём wake word: слабое «дыхание» синим
  Listening,  // слушаем команду: плавная радуга
  Recording,  // запись датасета: красный
  Setup,      // точка доступа для настройки: медленное оранжевое «дыхание»
};

void begin();
void setMode(Mode mode);
// Мигнуть times раз цветом (r, g, b). Поверх текущего режима.
// Если идёт вспышка flash(), мигание начнётся сразу после неё.
void blink(uint8_t times, uint8_t r, uint8_t g, uint8_t b, uint16_t onMs = 200, uint16_t offMs = 200);
// Короткая вспышка белым на полной яркости (без LED_BRIGHTNESS) поверх всего.
// Возвращает её длительность, мс.
uint32_t flash();
void update(uint32_t now);
// Диагностика (`led` в Serial): режим и последний отправленный цвет
void printState(Print &out);
}  // namespace Led
