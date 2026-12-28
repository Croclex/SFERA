#include "weather_words.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

namespace {
struct Out {
  char *p;
  size_t size;
  bool ok = true;
  void add(const char *id) {
    const size_t n = strlen(p);
    if (n + strlen(id) + 2 > size) {
      ok = false;
      return;
    }
    snprintf(p + n, size - n, n ? " %s" : "%s", id);
  }
  // sign: рядом мороз — и у тепла назвать знак
  void temp(int t, bool sign) {
    if (t < 0) add("minus");
    else if (t > 0 && sign) add("plus");
    char id[8];
    const int a = abs(t) > 50 ? 50 : abs(t);
    snprintf(id, sizeof(id), "t%02d", a);
    add(id);
  }
};

bool isSnow(int c) { return (c >= 71 && c <= 77) || c == 85 || c == 86; }
bool isIce(int c) { return c == 56 || c == 57 || c == 66 || c == 67; }
bool isRain(int c) { return (c > 50 && c < 70) || (c >= 80 && c <= 82); }

const char *sky(int c) {
  if (c == 45 || c == 48) return "wx_fog";
  return c <= 1 ? "wx_clear" : c == 2 ? "wx_partly" : "wx_overcast";
}

// Погода сейчас — по коду
const char *describe(int c) {
  if (c >= 95) return "wx_storm";
  if (isIce(c)) return "wx_ice";
  if (c == 71 || c == 77) return "wx_snow_l";
  if (c == 75 || c == 86) return "wx_snow_h";
  if (isSnow(c)) return "wx_snow";
  if (c > 50 && c < 60) return "wx_drizzle";
  if (c == 61 || c == 80) return "wx_rain_l";
  if (c == 65 || c == 82) return "wx_rain_h";
  if (isRain(c)) return "wx_rain";
  return sky(c);
}

// Осадки за часы (a, b]; нет — nullptr
const char *precipitation(const WeatherData &w, int a, int b) {
  float total = 0, peak = 0;
  int maxProb = 0, wetProb = 0, warmest = -100;
  bool storm = false, ice = false, snow = false, rain = false;
  for (int h = a + 1; h <= b && h < w.hours; h++) {
    if (w.prob[h] > maxProb) maxProb = w.prob[h];
    if (w.t[h] > warmest) warmest = w.t[h];
    if (w.rain[h] < 0.1f || w.prob[h] < 30) continue;
    total += w.rain[h];
    if (w.rain[h] > peak) peak = w.rain[h];
    if (w.prob[h] > wetProb) wetProb = w.prob[h];
    const int c = w.wmo[h];
    storm |= c >= 95;
    ice |= isIce(c);
    snow |= isSnow(c);
    rain |= isRain(c);
  }
  const bool wet = total > 0;
  if (!wet && maxProb < 50) return nullptr;
  if (!wet || (wetProb < 55 && !storm && !ice)) {
    const bool cold = wet ? snow && !rain : warmest <= 1;
    return cold ? "wx_maybe_snow" : "wx_maybe_rain";
  }
  if (storm) return "wx_storm";
  if (ice) return "wx_ice";
  if (snow && rain) return "wx_sleet";
  if (peak >= 4) return snow ? "wx_snow_h" : "wx_rain_h";
  if (total < 1.5f) return snow ? "wx_snow_l" : "wx_rain_l";
  return snow ? "wx_snow" : "wx_rain";
}

int extreme(const WeatherData &w, int a, int b, bool max) {
  int r = w.t[a];
  for (int h = a; h <= b && h < w.hours; h++)
    if (max ? w.t[h] > r : w.t[h] < r) r = w.t[h];
  return r;
}

// Самое частое небо за часы a…b
const char *skyOf(const WeatherData &w, int a, int b) {
  const char *best = "wx_overcast";
  int bestN = 0;
  for (int i = a; i <= b && i < w.hours; i++) {
    int n = 0;
    for (int k = a; k <= b && k < w.hours; k++) n += !strcmp(sky(w.wmo[k]), sky(w.wmo[i]));
    if (n > bestN) {
      bestN = n;
      best = sky(w.wmo[i]);
    }
  }
  return best;
}

bool mixed(int a, int b) { return (a < 0 && b > 0) || (a > 0 && b < 0); }
}  // namespace

bool weatherWords(const WeatherData &w, bool tomorrow, char *out, size_t size) {
  if (!size) return false;
  out[0] = 0;
  if (w.hours < WeatherData::HOURS || w.hour < 0 || w.hour > 23) return false;
  Out o{out, size};
  if (tomorrow) {
    const int day = extreme(w, 24 + 12, 24 + 17, true), eve = w.t[24 + 21];
    const bool sign = mixed(day, eve);
    o.add("wx_tomorrow");
    o.temp(day, sign);
    if (abs(eve - day) >= 3) {
      o.add("wx_evening");
      o.temp(eve, sign);
    }
    if (const char *p = precipitation(w, 24 + 7, 47)) {
      o.add(p);
    } else {
      o.add(skyOf(w, 24 + 9, 24 + 18));
      o.add("wx_dry");
    }
    return o.ok;
  }
  // Сейчас и что впереди: утром — день, днём — вечер, вечером — ночь
  const char *label;
  int next, end = 24;
  if (w.hour < 12) {
    label = "wx_day";
    next = extreme(w, 12, 17, true);
  } else if (w.hour < 17) {
    label = "wx_evening";
    next = w.t[21];
  } else {
    label = "wx_night";
    end = 31;
    next = extreme(w, 24, 31, false);
  }
  const bool sign = mixed(w.temp, next);
  o.add("now");
  o.temp(w.temp, sign);
  o.add(describe(w.code));
  o.add(label);
  o.temp(next, sign);
  const char *p = precipitation(w, w.hour, end);
  o.add(p ? p : "wx_dry");
  return o.ok;
}
