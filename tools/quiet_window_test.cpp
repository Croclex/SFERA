// Громкость окон модели на звуке с платы (src/quiet_window.h):
//   c++ -std=c++17 -Isrc -Iinclude tools/quiet_window_test.cpp -o /tmp/quiet_window_test
//   /tmp/quiet_window_test <файл.wav> …
// Печатает громкость и файл; «тихо» — команда из такого окна не принимается.
#include <cstdio>
#include <vector>

#include "quiet_window.h"

int main(int argc, char **argv) {
  for (int a = 1; a < argc; a++) {
    FILE *f = fopen(argv[a], "rb");
    if (!f) continue;
    fseek(f, 44, SEEK_SET);  // заголовок WAV
    std::vector<int16_t> x(2 * AUDIO_SAMPLE_RATE);
    x.resize(fread(x.data(), 2, x.size(), f));
    fclose(f);
    const float v = windowLoudness(x.data(), x.size());
    printf("%6.0f %s %s\n", v, v < QUIET_WINDOW_RMS ? "тихо" : "  — ", argv[a]);
  }
}
