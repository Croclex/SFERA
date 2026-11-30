#include "voice.h"

#include <LittleFS.h>

#include "audio_out.h"
#include "config.h"
#include "log.h"

namespace {
constexpr uint32_t BYTES_PER_MS = SPK_SAMPLE_RATE * 2 / 1000;  // PCM 16 бит моно

void pathOf(const char *id, size_t len, char *out, size_t outSize) {
  snprintf(out, outSize, VOICE_DIR "/%.*s.pcm", (int)len, id);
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
      pathOf(p, e - p, path, sizeof(path));
      File f = LittleFS.open(path, "r");
      if (f) {
        total += f.size() / BYTES_PER_MS;
        f.close();
        AudioOut::playFile(path);
      } else {
        Console::printf("[VOICE] нет фрагмента %s\n", path);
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

bool Voice::has(const char *id) {
  char path[32];
  pathOf(id, strlen(id), path, sizeof(path));
  return LittleFS.exists(path);
}

size_t Voice::count() {
  File dir = LittleFS.open(VOICE_DIR);
  if (!dir || !dir.isDirectory()) return 0;
  size_t n = 0;
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) n++;
  return n;
}
