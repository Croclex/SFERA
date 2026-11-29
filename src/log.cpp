#include "log.h"

#include <stdarg.h>

static SemaphoreHandle_t s_mutex = nullptr;

// Нативный USB (HWCDC): если кабель подключён, а порт на компьютере никто не
// читает, каждая запись ждёт до 20 × tx_timeout (по умолчанию 2 с). Логи пишем
// без ожидания (не влезло — потерялось), блокирующую запись включаем только
// на время передач, которые компьютер сам запросил и читает (rec, trig).
static void setTxTimeout(uint32_t ms) {
#if ARDUINO_USB_MODE && ARDUINO_USB_CDC_ON_BOOT
  Serial.setTxTimeoutMs(ms);
#else
  (void)ms;  // UART не блокируется, когда порт закрыт
#endif
}

void Console::begin() {
  s_mutex = xSemaphoreCreateMutex();
  setTxTimeout(0);
}

void Console::beginTransfer() {
  lock();
  setTxTimeout(200);
}

void Console::endTransfer() {
  Serial.flush();
  setTxTimeout(0);
  unlock();
}

void Console::lock() {
  if (s_mutex) xSemaphoreTake(s_mutex, portMAX_DELAY);
}

void Console::unlock() {
  if (s_mutex) xSemaphoreGive(s_mutex);
}

void Console::printf(const char *fmt, ...) {
  char buf[256];
  va_list args;
  va_start(args, fmt);
  vsnprintf(buf, sizeof(buf), fmt, args);
  va_end(args);

  lock();
  Serial.print(buf);
  unlock();
}
