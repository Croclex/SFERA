#pragma once

#include <Arduino.h>

#include "audio_stream.h"

// Два MAX98357 на I2S1: звуковые сигналы (тоны) и голосовые фрагменты из
// LittleFS (PCM 16 кГц моно, tools/build_voice.py). Всё ставится в одну
// очередь и играется по порядку отдельной задачей.
namespace AudioOut {
bool begin();

// Поставить тон в очередь (freqHz = 0 — пауза). Не блокирует.
void tone(uint16_t freqHz, uint16_t ms);

// Поставить в очередь PCM-файл из LittleFS. false, если очередь полна.
bool playFile(const char *path);

// Поставить в очередь PCM 16 кГц моно из памяти (ответ сервера). Буфер
// переходит во владение AudioOut и освобождается free() после проигрывания
// (и при ошибке).
bool playBuffer(int16_t *pcm, size_t samples);

// Поставить в очередь голос, который ещё скачивается: играет по мере
// загрузки, начиная с STREAM_PREBUFFER_MS. AudioOut становится слушателем
// потока и отпускает его (drop) после проигрывания или при ошибке.
bool playStream(AudioStream *stream);

// Поставить в очередь звук без конца (радио). Играет, пока его не прервут
// stop() или пока в очередь не встанет другой звук — тогда уступает: поток
// бросается (abandoned). AudioOut — слушатель потока и отпускает его (drop).
bool playLive(LiveStream *live);
// Сейчас играет радио (а не ждёт в очереди)
bool liveOn();

// Прервать текущий звук и очистить очередь
void stop();

// Громкость 1…VOLUME_STEPS (сохраняет Settings, здесь только применяется)
void setVolume(int step);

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
