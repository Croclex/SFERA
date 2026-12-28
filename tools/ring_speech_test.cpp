// Проверка speechAfterRing на звуке с платы (окна модели, tools/dump_triggers.py):
//   c++ -std=c++17 -Isrc -Iinclude tools/ring_speech_test.cpp -o /tmp/ring_speech_test
//   /tmp/ring_speech_test <файл.wav> …
// Для каждого файла — ответ, если писк кончился за 2,0 … 0,3 с до конца окна.
#include <stdio.h>

#include <vector>

#include "ring_speech.h"

int main(int argc, char **argv) {
  printf("писк кончился за, с:  2.0 1.6 1.2 1.0 0.8 0.6 0.4 0.3\n");
  for (int a = 1; a < argc; a++) {
    FILE *f = fopen(argv[a], "rb");
    if (!f) return 1;
    fseek(f, 44, SEEK_SET);
    std::vector<int16_t> x(2 * AUDIO_SAMPLE_RATE);
    x.resize(fread(x.data(), 2, x.size(), f));
    fclose(f);
    for (float s : {2.0f, 1.6f, 1.2f, 1.0f, 0.8f, 0.6f, 0.4f, 0.3f}) {
      const size_t tail = (size_t)(s * AUDIO_SAMPLE_RATE);
      printf(" %s ", speechAfterRing(x.data(), x.size(), x.size() > tail ? x.size() - tail : 0) ? "да" : " —");
    }
    printf("  %s\n", argv[a]);
  }
}
