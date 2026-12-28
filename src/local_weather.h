#pragma once

#include <Arduino.h>

// Погода без сервера: плата сама спрашивает Open-Meteo о своём городе и отвечает
// голосовыми фрагментами. Запасной путь — обычно погоду говорит сервер: он знает
// другие города и рассказывает подробнее. Координаты города присылает сервер
// (ответ /v1/board), они хранятся в NVS. Всё вызывать из loop().
namespace LocalWeather {
// Запросить и сказать. false — города или Wi-Fi нет, или запрос уже идёт.
// Не вышло — скажет «Сервер не отвечает». Начался новый разговор — промолчит
bool start(bool tomorrow);
void update();

// Модель узнала вопрос о погоде, но ответить должен сервер (запрос gen).
// Сервер не ответил — recall() запустит start()
void remember(bool tomorrow, uint32_t gen);
bool recall(uint32_t gen);

void setHome(float lat, float lon);
void printStatus();
}  // namespace LocalWeather
