#pragma once

#include <stddef.h>
#include <stdint.h>

// Ответ о погоде из голосовых фрагментов — когда сервера нет. Проще серверного
// (server/sfera_server/weather_text.py), но пороги те же. Без Arduino: проверяется
// на компьютере (tools/weather_words_test.cpp).
struct WeatherData {
  static constexpr int HOURS = 48;  // сегодня и завтра по местному времени города
  int hour;                         // который час сейчас, 0…23
  int temp, code;                   // сейчас
  int hours;                        // сколько часов заполнено
  int8_t t[HOURS];
  uint8_t wmo[HOURS];   // код погоды WMO
  uint8_t prob[HOURS];  // вероятность осадков, %
  float rain[HOURS];    // осадки за час до отметки, мм
};

// id фрагментов через пробел (data/v). false — данных не хватает
bool weatherWords(const WeatherData &w, bool tomorrow, char *out, size_t size);
