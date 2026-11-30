#include "settings.h"

#include <Preferences.h>

#include "config.h"

namespace {
Preferences s_prefs;
}

void Settings::begin() { s_prefs.begin("sfera", false); }

int Settings::volume() {
  const int v = s_prefs.getInt("vol", VOLUME_DEFAULT_STEP);
  return constrain(v, 1, VOLUME_STEPS);
}

void Settings::setVolume(int step) { s_prefs.putInt("vol", constrain(step, 1, VOLUME_STEPS)); }

// isKey: getString по отсутствующему ключу пишет ошибку NVS в лог
String Settings::wifiSsid() { return s_prefs.isKey("ssid") ? s_prefs.getString("ssid") : String(); }
String Settings::wifiPass() { return s_prefs.isKey("pass") ? s_prefs.getString("pass") : String(); }

void Settings::setWifi(const String &ssid, const String &pass) {
  if (ssid.isEmpty()) {
    s_prefs.remove("ssid");
    s_prefs.remove("pass");
    return;
  }
  s_prefs.putString("ssid", ssid);
  s_prefs.putString("pass", pass);
}

String Settings::timezone() { return s_prefs.isKey("tz") ? s_prefs.getString("tz") : String(TIMEZONE_POSIX); }
void Settings::setTimezone(const String &tz) { s_prefs.putString("tz", tz); }

String Settings::server() { return s_prefs.isKey("srv") ? s_prefs.getString("srv") : String(); }
void Settings::setServer(const String &hostPort) {
  if (hostPort.isEmpty()) s_prefs.remove("srv");
  else s_prefs.putString("srv", hostPort);
}

size_t Settings::loadBlob(const char *key, void *buf, size_t size) {
  return s_prefs.isKey(key) ? s_prefs.getBytes(key, buf, size) : 0;
}
void Settings::saveBlob(const char *key, const void *buf, size_t size) {
  if (size) s_prefs.putBytes(key, buf, size);
  else s_prefs.remove(key);
}
