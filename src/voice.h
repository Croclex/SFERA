#pragma once

#include <Arduino.h>
#include <time.h>

// Голосовые ответы из заранее синтезированных фрагментов (LittleFS /v/<id>.ul,
// µ-law, tools/build_voice.py). Каждая функция ставит фрагменты в очередь звука и
// возвращает их общую длительность, мс (0 — фрагментов нет, звучит сигнал
// ошибки).
namespace Voice {
// Один или несколько фрагментов по id подряд: say("now h14 m25")
uint32_t say(const char *ids);

// «Сейчас четырнадцать часов двадцать пять минут»
uint32_t sayTime(const tm &t);

// «Сегодня понедельник, тридцатое ноября»
uint32_t sayDate(const tm &t);

// Есть ли фрагмент (для диагностики `info`)
bool has(const char *id);
size_t count();
}  // namespace Voice
