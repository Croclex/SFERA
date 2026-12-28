#include "settings.h"

#include <Preferences.h>

#include "config.h"

namespace {
Preferences s_prefs;
}

void Settings::begin() { s_prefs.begin("sfera", false); }

int Settings::volume() {
  // До 16 шагов громкость хранилась в «vol» по шкале 1…10
  if (!s_prefs.isKey("vol16"))
    return s_prefs.isKey("vol") ? volumeFromTen(s_prefs.getInt("vol", VOLUME_VOICE_STEPS)) : VOLUME_DEFAULT_STEP;
  return constrain((int)s_prefs.getInt("vol16", VOLUME_DEFAULT_STEP), 1, VOLUME_STEPS);
}

void Settings::setVolume(int step) { s_prefs.putInt("vol16", constrain(step, 1, VOLUME_STEPS)); }

int Settings::volumeFromTen(int level) {
  level = constrain(level, 1, VOLUME_VOICE_STEPS);
  return (level * VOLUME_STEPS + VOLUME_VOICE_STEPS / 2) / VOLUME_VOICE_STEPS;
}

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

String Settings::serverRemote() { return s_prefs.isKey("srvr") ? s_prefs.getString("srvr") : String(); }
void Settings::setServerRemote(const String &url) {
  if (url.isEmpty()) s_prefs.remove("srvr");
  else s_prefs.putString("srvr", url);
}

String Settings::serverKey() { return s_prefs.isKey("skey") ? s_prefs.getString("skey") : String(); }
void Settings::setServerKey(const String &key) {
  if (key.isEmpty()) s_prefs.remove("skey");
  else s_prefs.putString("skey", key);
}

String Settings::home() { return s_prefs.isKey("home") ? s_prefs.getString("home") : String(); }
void Settings::setHome(const String &latLon) { s_prefs.putString("home", latLon); }

bool Settings::btWired() { return s_prefs.getBool("btw", false); }
void Settings::setBtWired(bool on) { s_prefs.putBool("btw", on); }
bool Settings::btSync() { return s_prefs.getBool("bts", true); }
void Settings::setBtSync(bool on) { s_prefs.putBool("bts", on); }

size_t Settings::loadBlob(const char *key, void *buf, size_t size) {
  return s_prefs.isKey(key) ? s_prefs.getBytes(key, buf, size) : 0;
}
void Settings::saveBlob(const char *key, const void *buf, size_t size) {
  if (size) s_prefs.putBytes(key, buf, size);
  else s_prefs.remove(key);
}
