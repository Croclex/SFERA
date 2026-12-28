#pragma once

#include <Arduino.h>

// Событие распознавания: метка класса из модели Edge Impulse
// (wake word или команда).
struct DetectionEvent {
  char label[32];
  float confidence;
  bool simulated;  // подано вручную через Serial
  uint32_t pos;    // позиция AudioIn конца окна модели (по ней событие
                   // относится к записанной фразе); 0 у simulated
};

namespace Detector {
// Запускает задачу распознавания (если модель есть) и запоминает очередь
// событий.
bool begin(QueueHandle_t events);

// true, если прошивка собрана с моделью Edge Impulse
bool hasModel();

// Пауза распознавания (например, во время записи датасета)
void setPaused(bool paused);

// Прогнать готовый клип (16 кГц, int16) через модель целиком и напечатать
// "#CLS метка=оценка ..." — проверка модели в обход микрофона (`cls`).
void classifyClip(const int16_t *samples, size_t n);

// Выгрузить в Serial звук последних срабатываний (окно модели, по которому
// сработало): "#TRG метка оценка мс байт\n" + PCM + "\n", в конце "#TRGEND\n".
// Читает tools/dump_triggers.py — так собираются ложные срабатывания.
void dumpCaptures(bool clear);

// Забыть сохранённые срабатывания без выгрузки (`trig drop`)
void dropCaptures();

// Вкл/выкл печать оценок всех классов на каждом шаге. Возвращает новое состояние.
bool toggleDebug();
void setDebug(bool on);

// Команды из окон, начавшихся раньше этой позиции AudioIn, не считать
// событиями: в них писк звонка. Кроме тех, где после писка слышна речь. Wake
// word проходит всегда — звонок им прерывают
void ignoreCommandsBefore(uint32_t pos);

// Подать событие вручную (тестовый режим / отладка без модели)
void inject(const char *label);

// Напечатать метки классов модели
void printLabels();

// До какой позиции AudioIn звук уже прошёл через модель
uint32_t processedPos();

// Весь ли звук [from, to) модель считала фоном (класс noise на всех окнах,
// которые его задевают). false, если таких окон в истории нет.
bool isNoise(uint32_t from, uint32_t to);
}  // namespace Detector
