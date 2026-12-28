#include "voice.h"

#include <LittleFS.h>

#include "audio_out.h"
#include "config.h"
#include "log.h"

namespace {
constexpr uint32_t SAMPLES_PER_MS = SPK_SAMPLE_RATE / 1000;

// Файл фрагмента: .ul — µ-law (байт на отсчёт), .pcm — 16 бит: такие остаются
// на плате, если прошивка обновилась по воздуху, а uploadfs ещё не делали.
// Возвращает длительность, мс; 0 — фрагмента нет
uint32_t find(const char *id, size_t len, char *out, size_t outSize) {
  for (const char *ext : {"ul", "pcm"}) {
    snprintf(out, outSize, VOICE_DIR "/%.*s.%s", (int)len, id, ext);
    if (!LittleFS.exists(out)) continue;
    File f = LittleFS.open(out, "r");
    if (!f) continue;
    const uint32_t samples = ext[0] == 'u' ? f.size() : f.size() / 2;
    f.close();
    return max<uint32_t>(samples / SAMPLES_PER_MS, 1);
  }
  return 0;
}
}  // namespace

uint32_t Voice::say(const char *ids) {
  uint32_t total = 0;
  bool missing = false;
  const char *p = ids;
  while (*p) {
    while (*p == ' ') p++;
    const char *e = p;
    while (*e && *e != ' ') e++;
    if (e > p) {
      char path[32];
      const uint32_t ms = find(p, e - p, path, sizeof(path));
      if (ms) {
        total += ms;
        AudioOut::playFile(path);
      } else {
        Console::printf("[VOICE] нет фрагмента %.*s\n", (int)(e - p), p);
        missing = true;
      }
    }
    p = e;
  }
  if (missing && total == 0) AudioOut::playError();
  return total;
}

uint32_t Voice::sayTime(const tm &t) {
  char ids[32];
  snprintf(ids, sizeof(ids), "now h%02d m%02d", t.tm_hour, t.tm_min);
  return say(ids);
}

uint32_t Voice::sayDate(const tm &t) {
  char ids[32];
  // tm_wday: 0 — воскресенье; во фрагментах wd1 — понедельник … wd7 — воскресенье
  const int wd = t.tm_wday == 0 ? 7 : t.tm_wday;
  snprintf(ids, sizeof(ids), "today wd%d d%02d mon%02d", wd, t.tm_mday, t.tm_mon + 1);
  return say(ids);
}

uint32_t Voice::sayTimerLeft(int32_t seconds) {
  if (seconds < 1) seconds = 1;
  if (seconds >= 120) seconds = (seconds + 30) / 60 * 60;
  const int h = seconds / 3600, m = seconds / 60 % 60, s = seconds % 60;
  if (h > 23 || !has("timer_in") || (s && !has("s01"))) return 0;
  char ids[32];
  int n = snprintf(ids, sizeof(ids), "timer_in");
  if (h) n += snprintf(ids + n, sizeof(ids) - n, " h%02d", h);
  if (m) n += snprintf(ids + n, sizeof(ids) - n, " m%02d", m);
  if (s) snprintf(ids + n, sizeof(ids) - n, " s%02d", s);
  Console::printf("[TIMER] осталось %d:%02d:%02d\n", h, m, s);
  return say(ids);
}

bool Voice::has(const char *id) {
  char path[32];
  return find(id, strlen(id), path, sizeof(path)) > 0;
}

size_t Voice::count() {
  File dir = LittleFS.open(VOICE_DIR);
  if (!dir || !dir.isDirectory()) return 0;
  size_t n = 0;
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) n++;
  return n;
}
