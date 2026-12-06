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

// Звук без конца (интернет-радио): кольцевой буфер в PSRAM. Писатель — задача
// радио (radio.cpp), слушатель — задача динамиков. Владельцев двое, как у
// AudioStream: буфер освобождает последний. Слушатель, бросивший поток (звук
// прервали: wake word, будильник, «Стоп»), ставит abandoned.
struct LiveStream {
  int16_t *buf = nullptr;
  uint32_t capacity = 0;
  std::atomic<uint32_t> head{0};       // записано всего (отсчётов)
  std::atomic<uint32_t> tail{0};       // прочитано всего
  std::atomic<bool> closed{false};     // писатель закончил
  std::atomic<bool> abandoned{false};  // слушатель ушёл
  std::atomic<bool> cut{false};        // писатель: не доигрывать накопленное
  std::atomic<int> refs{2};

  // samples округляется вверх до степени двойки: счётчики head/tail
  // переполняются через ~74 ч звука, и позиция в буфере не должна сбиться
  static LiveStream *create(uint32_t samples) {
    auto *s = new (std::nothrow) LiveStream();
    if (!s) return nullptr;
    uint32_t cap = 1;
    while (cap < samples) cap <<= 1;
    samples = cap;
    s->buf = static_cast<int16_t *>(ps_malloc(samples * sizeof(int16_t)));
    if (!s->buf) {
      delete s;
      return nullptr;
    }
    s->capacity = samples;
    return s;
  }

  uint32_t available() const { return head.load() - tail.load(); }
  uint32_t space() const { return capacity - available(); }

  // Писатель: сколько поместилось
  size_t write(const int16_t *src, size_t n) {
    n = min<size_t>(n, space());
    const uint32_t h = head.load();
    for (size_t k = 0; k < n; k++) buf[(h + k) % capacity] = src[k];
    head = h + n;
    return n;
  }

  // Слушатель: сколько прочитано
  size_t read(int16_t *dst, size_t n) {
    n = min<size_t>(n, available());
    const uint32_t t = tail.load();
    for (size_t k = 0; k < n; k++) dst[k] = buf[(t + k) % capacity];
    tail = t + n;
    return n;
  }

  void finish() {
    closed = true;
    release();
  }
  void drop() {
    abandoned = true;
    release();
  }

 private:
  void release() {
    if (--refs == 0) {
      free(buf);
      delete this;
    }
  }
};
