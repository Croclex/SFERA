#pragma once

#include <Arduino.h>

// Подавление эха (AEC из ESP-SR): из звука микрофона вычитается то, что
// играет динамик. Опорный сигнал — те же сэмплы, что уходят в I2S динамиков
// (pushRef из задачи динамиков). Звук доходит до микрофона позже, чем ушёл
// в I2S: буферы DMA, воздух, корпус. Эта задержка замеряется командой
// `aec cal` или кнопкой на странице настроек сервера: колонка играет пачки
// шума и ищет их в микрофоне взаимной корреляцией. Задержка хранится в NVS;
// после сборки корпуса её нужно замерить заново.
//
// Пока задержка не замерена, AEC выключен и микрофон идёт как есть.
namespace Aec {
void begin();

// Задача динамиков: стерео-кадры, только что записанные в I2S
void pushRef(const int16_t *stereo, size_t frames);

// Задача микрофона: блок raw (отсчёты rawPos…rawPos+n) → out. Возвращает,
// сколько отсчётов готово в out: с включённым AEC звук идёт кусками по
// размеру кадра AEC (out должен вмещать n + кадр AEC), без него — как есть.
size_t process(const int16_t *raw, size_t n, uint32_t rawPos, int16_t *out);

bool enabled();
void setEnabled(bool on);
int delayMs();                 // замеренная или заданная задержка, -1 — нет
void setDelayMs(int ms);       // вручную (страница настроек, `aec delay`)
bool calibrate();              // начать замер в фоне; false — уже идёт или нельзя
bool calibrating();
void printStatus();
// {"on":true,"delay_ms":71,"quality":0.82,"erle_db":17.5,"state":"ok","error":""}
String statusJson();
}  // namespace Aec
