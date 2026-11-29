#pragma once

#include <Arduino.h>

// Потокобезопасный вывод в Serial. Пока идёт бинарная передача записи
// (lock()/unlock()), остальные задачи ждут и не портят поток.
namespace Console {
void begin();
void printf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void lock();
void unlock();
// Бинарная передача по запросу компьютера: lock() + блокирующая запись,
// чтобы не терять байты. Обычные логи пишутся без ожидания и не тормозят
// колонку, когда монитор закрыт.
void beginTransfer();
void endTransfer();
}  // namespace Console
