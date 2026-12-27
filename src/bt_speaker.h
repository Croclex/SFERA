#pragma once

#include <Arduino.h>

// Внешняя Bluetooth-колонка (плата T203S, чип ATS2819). ESP32-S3 не умеет
// классический Bluetooth, поэтому SFERA только «нажимает» её кнопки (POWER —
// через оптопару, остальные напрямую) и смотрит, включена ли она. Подключение —
// README, «Bluetooth-колонка»; пины и длительности — config.h.
namespace BtSpeaker {
enum class Button { Power, Play, VolUp, VolDown };

// Отпустить все кнопки: вызывать в начале setup()
void begin();
void update(uint32_t now);

// Колонка включена: измеряет сейчас, нужен провод MODE
bool isOn();

// POWER и MODE подключены (`bt wired on`, хранится в NVS). Пока нет — голосовые
// команды остаются заглушками: вход без провода показывает случайное
bool wired();
void setWired(bool on);

enum class Start {
  Started,  // нажимаем; не вышло — update() скажет голосом
  Already,  // уже включена / выключена
  Busy,     // прошлое нажатие ещё не закончилось
};
Start power(bool on);

// Общая громкость (`bt sync`, по умолчанию включена): steps нажатий VOL+ (> 0)
// или VOL− (< 0), их делает update(). Колонка выключена — ничего не нажимает.
// Нужны провода VOL+, VOL− и MODE; POWER не нужен
void changeVolume(int steps);
// Выставить колонке уровень SFERA (шагов поровну): убавить до нуля и прибавить.
// Настоящей громкости колонки плата не видит. После включения колонки — сама
void alignVolume();
void setSync(bool on);

// Нажать кнопку на ms (1…BT_PRESS_MAX_MS) без проверок — `bt press`.
// Отпускает таймер, а не loop(): его задержки нажатие не удлиняют
bool press(Button b, uint32_t ms);

const char *name(Button b);  // «power», «play», «vol+», «vol-»
bool find(const char *name, Button &b);

void printStatus();
}  // namespace BtSpeaker
