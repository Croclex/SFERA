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

String server();  // домашний: "http://192.168.1.10:8765"; пусто — не задан
void setServer(const String &hostPort);
String serverRemote();  // через интернет: "https://….ts.net"
void setServerRemote(const String &url);
String serverKey();  // ключ доступа к серверу
void setServerKey(const String &key);

// Будильники — двоичный блок (alarms.cpp)
size_t loadBlob(const char *key, void *buf, size_t size);
void saveBlob(const char *key, const void *buf, size_t size);
}  // namespace Settings
