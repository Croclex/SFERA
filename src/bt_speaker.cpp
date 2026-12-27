#include "bt_speaker.h"

#include <driver/gpio.h>
#include <esp_timer.h>

#include <atomic>

#include "audio_out.h"
#include "config.h"
#include "log.h"
#include "server_link.h"
#include "settings.h"

namespace {
struct Pin {
  const char *name;
  gpio_num_t gpio;
  bool direct;  // открытый сток прямо на линии кнопки; иначе — оптопара
};
// Порядок — как в BtSpeaker::Button
const Pin kPins[] = {
    {"power", (gpio_num_t)BT_POWER_PIN, false},
    {"play", (gpio_num_t)BT_PLAY_PIN, true},
    {"vol+", (gpio_num_t)BT_VOL_UP_PIN, true},
    {"vol-", (gpio_num_t)BT_VOL_DOWN_PIN, true},
};

void setPressed(const Pin &p, bool on) { gpio_set_level(p.gpio, on != p.direct); }

esp_timer_handle_t s_timer = nullptr;
std::atomic<bool> s_pressing{false};
bool s_wired = false;

bool s_on = false;       // колонка включена (после BT_SENSE_STABLE_MS без перемен)
bool s_raw = false;      // последнее измерение
uint32_t s_rawSince = 0;
uint32_t s_lastSense = 0;

bool s_waiting = false;  // ждём, что колонка включится / выключится
bool s_want = false;
uint32_t s_deadline = 0;

// Общая громкость. Всё — из loop()
bool s_sync = false;
int s_volPending = 0;    // сколько ещё нажать: > 0 — VOL+, < 0 — VOL−
uint32_t s_volNext = 0;  // раньше не нажимать
bool s_zeroing = false;  // убавляем до нуля, потом прибавим до уровня SFERA
bool s_alignDue = false;  // колонка включилась: выровнять в s_alignAt
uint32_t s_alignAt = 0;

void cancelVolume() {
  s_volPending = 0;
  s_zeroing = s_alignDue = false;
}

void startAlign(uint32_t now) {
  // Идущее нажатие доигрывает: pressPin не начнёт новое раньше
  if (!s_volPending) s_volNext = now;
  s_volPending = -(VOLUME_STEPS + BT_ALIGN_EXTRA);
  s_zeroing = true;
  s_alignDue = false;
}

void release(void * = nullptr) {
  for (const Pin &p : kPins) setPressed(p, false);
  s_pressing = false;
}

bool pressPin(BtSpeaker::Button b, uint32_t ms) {
  // Без таймера отпускать некому — лучше не нажимать
  if (!s_timer || ms == 0 || ms > BT_PRESS_MAX_MS || s_pressing.exchange(true)) return false;
  // Сначала нажать: иначе короткий таймер отпустил бы кнопку раньше нажатия
  setPressed(kPins[(int)b], true);
  if (esp_timer_start_once(s_timer, (uint64_t)ms * 1000) != ESP_OK) {
    release();
    return false;
  }
  return true;
}

void updateVolume(uint32_t now) {
  if (s_alignDue && (int32_t)(now - s_alignAt) >= 0) startAlign(now);
  if (s_zeroing && !s_volPending) {
    s_zeroing = false;
    s_volPending = Settings::volume();
    Console::printf("[BT] выравниваю громкость колонки: %d/%d\n", s_volPending, VOLUME_STEPS);
  }
  if (!s_volPending || s_pressing || (int32_t)(now - s_volNext) < 0) return;
  const bool up = s_volPending > 0;
  if (!pressPin(up ? BtSpeaker::Button::VolUp : BtSpeaker::Button::VolDown, BT_VOL_PRESS_MS)) return;
  s_volNext = now + BT_VOL_PRESS_MS + BT_VOL_GAP_MS;
  s_volPending += up ? -1 : 1;
}

uint32_t senseMv() {
  uint32_t sum = 0;
  for (int i = 0; i < 4; i++) sum += analogReadMilliVolts(BT_SENSE_PIN);
  return sum / 4;
}
}  // namespace

void BtSpeaker::begin() {
  // Через драйвер IDF, а не pinMode/digitalWrite: уровень «отпущено» нужно
  // задать до включения выхода, иначе кнопка на миг нажмётся
  for (const Pin &p : kPins) {
    setPressed(p, false);
    gpio_config_t c = {};
    c.pin_bit_mask = 1ULL << p.gpio;
    c.mode = p.direct ? GPIO_MODE_OUTPUT_OD : GPIO_MODE_OUTPUT;
    c.pull_up_en = GPIO_PULLUP_DISABLE;  // линию подтягивает сама колонка
    c.pull_down_en = GPIO_PULLDOWN_DISABLE;
    c.intr_type = GPIO_INTR_DISABLE;
    gpio_config(&c);
  }
  const esp_timer_create_args_t args = {.callback = release, .arg = nullptr, .dispatch_method = ESP_TIMER_TASK,
                                        .name = "bt_release", .skip_unhandled_events = false};
  if (esp_timer_create(&args, &s_timer) != ESP_OK) s_timer = nullptr;
  s_wired = Settings::btWired();
  s_sync = Settings::btSync();
  // Перезагрузилась только SFERA — громкость колонки прежняя, не выравниваем
  if (s_wired || s_sync) s_on = s_raw = senseMv() >= BT_SENSE_ON_MV;
}

void BtSpeaker::setSync(bool on) {
  Settings::setBtSync(on);
  s_sync = on;
  cancelVolume();
  s_rawSince = millis();
  if (on) s_on = s_raw = senseMv() >= BT_SENSE_ON_MV;
}

void BtSpeaker::alignVolume() {
  if (!s_sync || s_alignDue) return;  // выровняет сама, уже по новому уровню
  if (!isOn()) {
    Console::printf("[BT] колонка выключена — выровняю, когда включится\n");
    return;
  }
  startAlign(millis());
}

void BtSpeaker::changeVolume(int steps) {
  // Пока выравниваем, уровень возьмётся из настроек, когда дойдём до нуля
  if (!s_sync || !steps || s_zeroing || s_alignDue) return;
  if (!isOn()) {
    Console::printf("[BT] колонка выключена — её громкость не меняю\n");
    return;
  }
  // Новая команда в другую сторону складывается с тем, что ещё не нажато
  if (!s_volPending) s_volNext = millis();
  s_volPending = constrain(s_volPending + steps, -VOLUME_STEPS, VOLUME_STEPS);
  Console::printf("[BT] громкость колонки: %+d\n", steps);
}

bool BtSpeaker::isOn() { return senseMv() >= BT_SENSE_ON_MV; }

bool BtSpeaker::wired() { return s_wired; }

void BtSpeaker::setWired(bool on) {
  Settings::setBtWired(on);
  s_wired = on;
  s_waiting = false;
  s_rawSince = millis();
  if (on) s_on = s_raw = senseMv() >= BT_SENSE_ON_MV;
}

bool BtSpeaker::press(Button b, uint32_t ms) {
  if (!pressPin(b, ms)) return false;
  Console::printf("[BT] нажимаю %s на %lu мс\n", name(b), (unsigned long)ms);
  return true;
}

const char *BtSpeaker::name(Button b) { return kPins[(int)b].name; }

bool BtSpeaker::find(const char *name, Button &b) {
  for (size_t i = 0; i < sizeof(kPins) / sizeof(kPins[0]); i++) {
    if (strcmp(kPins[i].name, name)) continue;
    b = (Button)i;
    return true;
  }
  return false;
}

BtSpeaker::Start BtSpeaker::power(bool on) {
  if (s_waiting || s_pressing) return Start::Busy;
  if (s_on == on) return Start::Already;
  const uint32_t ms = on ? BT_POWER_ON_MS : BT_POWER_OFF_MS;
  if (!press(Button::Power, ms)) return Start::Busy;
  s_waiting = true;
  s_want = on;
  s_deadline = millis() + ms + BT_POWER_WAIT_MS;
  return Start::Started;
}

void BtSpeaker::update(uint32_t now) {
  updateVolume(now);
  if ((!s_wired && !s_sync) || now - s_lastSense < BT_SENSE_EVERY_MS) return;
  s_lastSense = now;
  const bool raw = senseMv() >= BT_SENSE_ON_MV;
  if (raw != s_raw) {
    s_raw = raw;
    s_rawSince = now;
  }
  // Кнопка MODE, нажатая рукой, тоже роняет линию в 0 — короткое не считаем
  if (s_on != s_raw && now - s_rawSince >= BT_SENSE_STABLE_MS) {
    s_on = s_raw;
    Console::printf("[BT] колонка %s\n", s_on ? "включена" : "выключена");
    cancelVolume();
    if (s_on && s_sync) {
      s_alignDue = true;
      s_alignAt = now + BT_ALIGN_DELAY_MS;
    }
  }
  if (!s_waiting || s_pressing) return;
  if (s_on == s_want) {
    s_waiting = false;
  } else if ((int32_t)(now - s_deadline) >= 0) {
    s_waiting = false;
    Console::printf("[BT] колонка не %s\n", s_want ? "включилась" : "выключилась");
    if (!Backend::say(s_want ? "Не получилось включить блютуз колонку." : "Не получилось выключить блютуз колонку."))
      AudioOut::playError();
  }
}

void BtSpeaker::printStatus() {
  const uint32_t mv = senseMv();
  Console::printf("[BT] POWER и MODE: %s; на входе GPIO%d %lu мВ — колонка %s%s\n", s_wired ? "подключены" : "не подключены",
                  BT_SENSE_PIN, (unsigned long)mv, mv >= BT_SENSE_ON_MV ? "включена" : "выключена",
                  s_wired ? "" : " (без провода к MODE не верить)");
  Console::printf("[BT] общая громкость с SFERA: %s\n", s_sync ? "да" : "нет (bt sync on)");
  Console::printf("[BT] bt on|off, bt press power|play|vol+|vol- <мс>, bt wired on|off, bt sync on|off\n");
}
