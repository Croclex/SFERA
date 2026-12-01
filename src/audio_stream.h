#pragma once
// Голос ответа, который ещё скачивается: задача связи (server_link.cpp) пишет
// PCM в буфер и двигает filled, задача динамиков (audio_out.cpp) играет то,
// что уже пришло. Так ответ начинает звучать, не дожидаясь конца загрузки —
// через интернет она идёт ~33 КБ/с.
//
// Владельцев двое — писатель и слушатель; буфер освобождает последний.
// Слушатель, бросивший поток (звук прервали, ответ устарел), ставит
// abandoned — писатель перестаёт качать.

#include <Arduino.h>

#include <atomic>

struct AudioStream {
  int16_t *pcm = nullptr;
  uint32_t capacity = 0;              // отсчётов в ответе всего
  std::atomic<uint32_t> filled{0};    // сколько уже пришло
  std::atomic<bool> done{false};      // писатель закончил (filled окончательное)
  std::atomic<bool> abandoned{false}; // слушатель ушёл — дальше качать незачем
  std::atomic<int> refs{2};

  static AudioStream *create(uint32_t samples) {
    auto *s = new (std::nothrow) AudioStream();
    if (!s) return nullptr;
    s->pcm = static_cast<int16_t *>(ps_malloc(samples * sizeof(int16_t)));
    if (!s->pcm) {
      delete s;
      return nullptr;
    }
    s->capacity = samples;
    return s;
  }

  // Писатель: всё записано (или загрузка оборвалась)
  void finish() {
    done = true;
    release();
  }

  // Слушатель: доиграл или бросил
  void drop() {
    abandoned = true;
    release();
  }

 private:
  void release() {
    if (--refs == 0) {
      free(pcm);
      delete this;
    }
  }
};
