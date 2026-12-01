#pragma once

#include <Arduino.h>

// Точка доступа для настройки без компьютера: сеть SETUP_AP_SSID со
// страницей http://192.168.4.1 (телефон открывает её сам — captive portal).
// На странице: сеть Wi-Fi и пароль, адреса сервера, ключ доступа.
//
// Включается сама, если Wi-Fi не настроен или колонка не может подключиться
// дольше SETUP_AUTO_AFTER_MS; вручную — командой `setup` в мониторе.
// Выключается после удачного подключения или через SETUP_IDLE_MS без
// обращений к странице (если Wi-Fi работает).
namespace Portal {
void begin();
void update(uint32_t now);  // из loop(): обработка страницы и авто-включение
bool start(const char *reason);
void stop();
bool active();
}  // namespace Portal
