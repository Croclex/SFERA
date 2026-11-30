#pragma once

#include <Arduino.h>

// Настройки, которые переживают перезагрузку (NVS, пространство "sfera").
namespace Settings {
void begin();

int volume();  // 1…VOLUME_STEPS
void setVolume(int step);

String wifiSsid();
String wifiPass();
void setWifi(const String &ssid, const String &pass);  // пустой ssid — забыть сеть

String timezone();  // POSIX TZ
void setTimezone(const String &tz);
}  // namespace Settings
