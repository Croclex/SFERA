#pragma once

#include <Arduino.h>

// Обновление прошивки по воздуху из релизов GitHub (OTA_REPO).
//
// Проверка: через OTA_BOOT_CHECK_MS после включения, каждую ночь в
// OTA_NIGHT_HOUR:OTA_NIGHT_MIN, по голосу («обнови прошивку»), командой
// /update бота Telegram и командой `ota check` / `ota update`. Если версия релиза новее, плата скачивает
// sfera-<env>.bin во второй раздел, проверяет подпись (src/ota_key.h) и
// перезагружается — когда ничем не занята (не звонит будильник, не идёт
// таймер или разговор).
//
// Откат: новая прошивка помечается рабочей через OTA_VALID_WIFI_MS с Wi-Fi.
// Если до этого плата перезагрузится (упала, зависла), загрузчик вернёт
// прежнюю версию, а эта версия больше не ставится автоматически.
namespace Ota {
enum class Source : uint8_t { Auto, Voice, Serial, Telegram };

void begin();
void update(uint32_t now);  // из loop()

// Проверить релиз. Serial: найденное ставится сразу (`ota update`) или
// только показывается (`ota check`).
bool check(Source src, bool install = true);

bool installing();  // идёт скачивание — колонка не слушает
bool quietBoot();   // перезагрузка после ночного обновления: без сигнала старта
void printStatus();
}  // namespace Ota
