#pragma once

#include <Arduino.h>
#include <time.h>

// Wi-Fi и точное время. Подключение к сохранённой сети идёт в фоне, время
// берётся по NTP и переводится в местное по часовому поясу из Settings.
// Без сети время можно установить вручную (`time 2026-11-30 14:25`): часы
// платы идут, пока есть питание.
namespace WallClock {
void begin();
void update(uint32_t now);  // переподключение после обрыва

// true, если время известно (NTP или вручную); t — местное время
bool now(tm &t);

// Новая сеть (сохраняется в NVS и сразу подключается). Пустой ssid — забыть.
void setWifi(const String &ssid, const String &pass);
void setTimezone(const String &posixTz);
// Ручная установка местного времени
bool setManual(int year, int mon, int day, int hour, int min);

// Список видимых сетей 2,4 ГГц (`wifi scan`), блокирует на 2–4 с
void scan();

// Причина последней неудачи подключения, по-русски (для страницы настройки)
const char *lastError();

// Состояние для `time` и `info`
void printStatus();
}  // namespace WallClock
