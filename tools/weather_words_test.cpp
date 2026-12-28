// Проверка ответа о погоде из фрагментов (src/weather_words.cpp) на компьютере:
//   c++ -std=c++17 -Isrc tools/weather_words_test.cpp src/weather_words.cpp -o /tmp/ww && /tmp/ww
#include <stdio.h>
#include <string.h>

#include "weather_words.h"

static int failed = 0;
static WeatherData base(int hour, int temp, int code) {
  WeatherData w{};
  w.hour = hour, w.temp = temp, w.code = code, w.hours = 48;
  for (int i = 0; i < 48; i++) w.t[i] = temp, w.wmo[i] = code;
  return w;
}
static void check(const char *what, const WeatherData &w, bool tomorrow, const char *want) {
  char got[160];
  const bool ok = weatherWords(w, tomorrow, got, sizeof(got));
  const bool pass = want ? ok && !strcmp(got, want) : !ok;
  printf("%s %s: %s\n", pass ? "ok  " : "FAIL", what, got);
  if (!pass) printf("     ждали: %s\n", want ? want : "(отказ)"), failed++;
}
int main() {
  WeatherData w = base(9, 5, 0);
  w.t[14] = 11;
  check("утро, ясно", w, false, "now t05 wx_clear wx_day t11 wx_dry");
  w = base(14, 2, 3);
  w.t[21] = -4;
  for (int h = 18; h < 22; h++) w.rain[h] = 0.6f, w.prob[h] = 80, w.wmo[h] = 73;
  check("день, вечером снег", w, false, "now plus t02 wx_overcast wx_evening minus t04 wx_snow");
  w = base(22, -1, 71);
  w.t[29] = -7;
  check("вечер, снег кончается", w, false, "now minus t01 wx_snow_l wx_night minus t07 wx_dry");
  w = base(23, 0, 2);
  w.prob[26] = 60;
  check("ноль и возможный снег", w, false, "now t00 wx_partly wx_night t00 wx_maybe_snow");
  w = base(10, 20, 1);
  w.t[45] = 14;
  w.rain[40] = 5, w.prob[40] = 90, w.wmo[40] = 65;
  check("завтра ливень", w, true, "wx_tomorrow t20 wx_evening t14 wx_rain_h");
  w = base(10, 20, 1);
  check("завтра ясно", w, true, "wx_tomorrow t20 wx_clear wx_dry");
  w.rain[40] = 1, w.prob[40] = 40, w.wmo[40] = 61;
  check("завтра возможен дождь", w, true, "wx_tomorrow t20 wx_maybe_rain");
  w.wmo[40] = 95, w.prob[40] = 80;
  check("завтра гроза", w, true, "wx_tomorrow t20 wx_storm");
  w.hours = 20;
  check("мало данных", w, true, nullptr);
  char tiny[10];
  w = base(9, 5, 0);
  if (weatherWords(w, false, tiny, sizeof(tiny))) printf("FAIL маленький буфер\n"), failed++;
  printf(failed ? "ошибок: %d\n" : "всё верно\n", failed);
  return failed != 0;
}
