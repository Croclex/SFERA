#pragma once

#include <Arduino.h>

// Два MAX98357 на I2S1. Пока синтезирует звуковые сигналы
// (TTS/WAV-файлы можно добавить позже).
namespace AudioOut {
bool begin();

// Поставить тон в очередь (freqHz = 0 — пауза). Не блокирует.
void tone(uint16_t freqHz, uint16_t ms);

// Готовые сигналы
void playStartup();
void playWake();     // услышал wake word
void playOk();       // команда распознана
void playTimeout();  // вернулся к ожиданию wake word
void playError();

// true, пока звук играет (и ещё немного после) — чтобы детектор
// не реагировал на собственный звук колонки.
bool isBusy();

// Диагностика: играет тон 3 с и проверяет, что на пинах BCLK/LRC/DIN
// действительно есть сигнал (команда `spk`).
void selfTest();
}  // namespace AudioOut
