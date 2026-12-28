"""Разбор фраз правилами. Запуск: .venv-server/bin/python -m pytest server/tests -q"""

import json
from datetime import datetime

import pytest

from sfera_server.numbers import digits_to_words, tokens_with_numbers, with_unit, words
from sfera_server.rules import parse

NOW = datetime(2026, 11, 30, 14, 25)  # понедельник, 14:25


def p(text):
    r = parse(text, NOW)
    return (r.intent, r.slots) if r else None


@pytest.mark.parametrize("text, hour, minute, day", [
    # 24-часовой формат: без «утра/вечера» время понимается буквально
    ("Поставь будильник на семь тридцать", 7, 30, "tomorrow"),
    ("поставь будильник на 7:30", 7, 30, "tomorrow"),
    ("Поставь будильник на 7.30.", 7, 30, "tomorrow"),
    ("поставь будильник на девятнадцать ноль ноль", 19, 0, "today"),
    ("поставь будильник на семь ноль пять", 7, 5, "tomorrow"),
    ("поставь будильник на 14:30", 14, 30, "today"),
    ("поставь будильник на четырнадцать двадцать", 14, 20, "tomorrow"),  # уже прошло
    ("поставь будильник на 10 часов 15 минут", 10, 15, "tomorrow"),
    ("поставь будильник на двадцать три часа", 23, 0, "today"),
    ("разбуди меня в шесть", 6, 0, "tomorrow"),
    ("Поставь будильник на 645.", 6, 45, "tomorrow"),
    ("Поставь будильник на 19-00.", 19, 0, "today"),
    ("Поставь будильник на 19-0-0.", 19, 0, "today"),
    ("Поставь будильник на 6-45.", 6, 45, "tomorrow"),
    ("поставь будильник на 1930", 19, 30, "today"),
    # 12-часовой формат
    ("Поставь будильник на семь тридцать утра", 7, 30, "tomorrow"),
    ("поставь будильник на восемь вечера", 20, 0, "today"),
    ("поставь будильник на 8 вечера", 20, 0, "today"),
    ("поставь будильник на два часа дня", 14, 0, "tomorrow"),
    ("поставь будильник на три часа дня", 15, 0, "today"),
    ("поставь будильник на одиннадцать ночи", 23, 0, "today"),
    ("поставь будильник на двенадцать ночи", 0, 0, "tomorrow"),
    ("поставь будильник на час ночи", 1, 0, "tomorrow"),
    ("будильник на полвосьмого утра", 7, 30, "tomorrow"),
    ("будильник на половину восьмого", 7, 30, "tomorrow"),
    ("поставь будильник на без пятнадцати восемь утра", 7, 45, "tomorrow"),
    ("поставь будильник на без четверти девять вечера", 20, 45, "today"),
    ("будильник на четверть восьмого", 7, 15, "tomorrow"),
    # день
    ("поставь будильник на завтра на восемнадцать", 18, 0, "tomorrow"),
    ("поставь будильник на сегодня на девятнадцать", 19, 0, "today"),
    # относительное время
    ("разбуди меня через 20 минут", 14, 45, "today"),
    ("поставь будильник через полтора часа", 15, 55, "today"),
    ("разбуди через десять часов", 0, 25, "tomorrow"),
])
def test_alarm(text, hour, minute, day):
    r = p(text)
    assert r == ("alarm_set", {"hour": hour, "minute": minute, "day": day}), r


def test_alarm_without_time():
    assert p("поставь будильник")[0] == "none"


def test_alarm_cancel_and_list():
    assert p("отмени будильник на семь") == ("alarm_cancel", {"hour": 7, "minute": 0})
    assert p("удали будильник") == ("alarm_cancel", {})
    assert p("какие будильники стоят") == ("alarm_list", {})


@pytest.mark.parametrize("text, seconds", [
    ("поставь таймер на пять минут", 300),
    ("Таймер на 5 минут.", 300),
    ("таймер на полтора часа", 5400),
    ("таймер на час двадцать", 4800),
    ("поставь таймер на 2 часа 30 минут", 9000),
    ("поставь таймер на два часа тридцать минут", 9000),
    ("таймер на полчаса", 1800),
    ("таймер на две с половиной минуты", 150),
    ("засеки десять секунд", 10),
    ("поставь таймер на один час и пятнадцать минут", 4500),
    ("таймер на минуту", 60),
    ("таймер на час", 3600),
    ("поставь таймер на двадцать одну минуту", 1260),
    ("таймер на три минуты тридцать секунд", 210),
])
def test_timer(text, seconds):
    assert p(text) == ("timer_set", {"seconds": seconds})


def test_timer_cancel():
    assert p("отмени таймер") == ("timer_cancel", {})


@pytest.mark.parametrize("text, when, city", [
    ("какая сегодня погода в москве", "today", "москве"),
    ("Какая завтра погода в Санкт-Петербурге?", "tomorrow", "санкт-петербурге"),
    ("погода в нью-йорке на завтра", "tomorrow", "нью-йорке"),
    ("какая погода будет в батуми послезавтра", "after_tomorrow", "батуми"),
    ("сколько градусов за окном", "now", None),
    ("какая погода", "today", None),
    ("какая сейчас погода", "now", None),
    ("сколько градусов в тбилиси", "today", "тбилиси"),
])
def test_weather(text, when, city):
    assert p(text) == ("weather", {"when": when, "city": city})


def test_reminder():
    assert p("напомни мне купить хлеб в семь вечера") == (
        "reminder_set", {"hour": 19, "minute": 0, "day": "today", "text": "купить хлеб"})
    assert p("напомни позвонить маме через час") == (
        "reminder_set", {"hour": 15, "minute": 25, "day": "today", "text": "позвонить маме"})


def test_time_date_volume_music():
    assert p("который час") == ("time", {})
    assert p("Сколько сейчас времени?") == ("time", {})
    assert p("какое сегодня число") == ("date", {})
    assert p("громкость пять") == ("volume_set", {"level": 5})


@pytest.mark.parametrize("text, intent, steps", [
    ("Громче.", "volume_up", 1),
    ("Сделай погромче", "volume_up", 1),
    ("Громче. Громче. Громче.", "volume_up", 3),
    ("громче на два", "volume_up", 2),
    ("прибавь звук", "volume_up", 1),
    ("увеличь громкость", "volume_up", 1),
    ("Тише.", "volume_down", 1),
    ("Еще тише. Тише.", "volume_down", 2),
    ("сделай потише", "volume_down", 1),
    ("Сделай тиши.", "volume_down", 1),
    ("убавь звук", "volume_down", 1),
    ("уменьши громкость на три", "volume_down", 3),
])
def test_volume_step(text, intent, steps):
    assert p(text) == (intent, {"steps": steps})


def test_volume_step_not_matched():
    assert p("тихо") == ("bye", {"thanks": False})  # «тихо» — конец разговора, не громкость
    assert p("громче или тише") is None
    assert p("поставь музыку queen") == ("music_play", {"query": "queen"})
    assert p("включи песню группы кино") == ("music_play", {"query": "группы кино"})


@pytest.mark.parametrize("text, intent", [
    ("Пауза.", "music_pause"),
    ("Поставь на паузу.", "music_pause"),
    ("Поставь музыку на паузу, пожалуйста", "music_pause"),
    ("Выключи музыку.", "music_pause"),
    ("Останови музыку", "music_pause"),
    ("Продолжи.", "music_resume"),
    ("Продолжим музыку.", "music_resume"),
    ("Продолжай музыку", "music_resume"),
    ("Включи музыку", "music_resume"),
    ("Поставь музыку", "music_resume"),
    ("Сними с паузы", "music_resume"),
    ("Нажми плей", "music_button"),
    ("Нажми, пли.", "music_button"),
    ("Нажми play.", "music_button"),
    ("Плей", "music_button"),
    ("Подожди плей.", "music_button"),
    ("Ножми плей.", "music_button"),
    ("Ножми Play.", "music_button"),
    ("Нажмите плей", "music_button"),
    ("Подожди, play", "music_button"),
])
def test_player(text, intent):
    assert p(text) == (intent, {})


@pytest.mark.parametrize("text", ["сделай паузу на пять минут", "продолжай", "что такое пауза", "нажми на кнопку",
                                  "продолжи рассказ", "включи", "поставь", "пли",
                                  "подожди", "подожди пять минут", "подожди плеер", "ножми на кнопку", "ножми"])
def test_not_player(text):
    r = p(text)
    assert r is None or not r[0].startswith("music_")


def test_unknown():
    assert p("привет как дела") is None
    assert p("расскажи анекдот") is None


def test_numbers():
    assert tokens_with_numbers("двадцать пять минут") == [25, "минут"]
    assert tokens_with_numbers("семь тридцать") == [7, 30]
    assert tokens_with_numbers("сто двадцать три") == [123]
    assert words(21, "f") == "двадцать одна"
    assert words(2, "f", "acc") == "две"
    assert words(1, "f", "acc") == "одну"
    assert words(0) == "ноль"
    assert words(-7) == "минус семь"
    assert words(1500) == "тысяча пятьсот"
    assert words(2000) == "две тысячи"
    assert with_unit(21, "минуту", "минуты", "минут", "f", "acc") == "двадцать одну минуту"
    assert with_unit(5, "градус", "градуса", "градусов") == "пять градусов"
    assert with_unit(12, "час", "часа", "часов") == "двенадцать часов"
    assert digits_to_words("Высота 8848 метров") == "Высота восемь тысяч восемьсот сорок восемь метров"


def test_board_replies():
    from sfera_server.replies import alarm_list_reply, timer_left_reply
    assert alarm_list_reply([]) == "Будильников нет."
    assert alarm_list_reply([{"hour": 7, "minute": 30, "day": "tomorrow"}]) == \
        "Будильник на семь часов тридцать минут, завтра."
    assert alarm_list_reply([{"hour": 7, "minute": 0, "day": "today"}, {"hour": 21, "minute": 1, "day": "tomorrow"}]) == \
        "Будильники: на семь часов, сегодня; на двадцать один час одну минуту, завтра."
    assert timer_left_reply(0) == "Таймер не запущен."
    assert timer_left_reply(90) == "Таймер прозвенит через одну минуту тридцать секунд."
    assert timer_left_reply(299) == "Таймер прозвенит через пять минут."


@pytest.mark.parametrize("text, intent, slots", [
    ("отмени будильник", "alarm_cancel", {}),
    ("отмени будильник на 7:30", "alarm_cancel", {"hour": 7, "minute": 30}),
    ("удали все будильники", "alarm_cancel", {"all": True}),
    ("отмени напоминание", "reminder_cancel", {}),
    ("удали напоминание на 9:00", "reminder_cancel", {"hour": 9, "minute": 0}),
    ("удали все напоминания", "reminder_cancel", {"all": True}),
    ("отмени напоминание позвонить маме", "reminder_cancel", {}),
])
def test_cancel(text, intent, slots):
    assert p(text) == (intent, slots)


def test_reminder_without_verb():
    # раньше падало с StopIteration (HTTP 500)
    r = parse("поставь напоминание на 9:00 позвонить маме", NOW)
    assert r.intent == "reminder_set" and (r.slots["hour"], r.slots["minute"]) == (9, 0)


def test_cancel_replies():
    from sfera_server.replies import build
    from sfera_server.rules import Parsed
    assert build(Parsed("alarm_cancel", {"all": True}), NOW, "Тбилиси") == "Удаляю все будильники."
    assert build(Parsed("reminder_cancel", {"hour": 9, "minute": 0}), NOW, "Тбилиси") == \
        "Отменяю напоминание на девять часов."
    assert build(Parsed("reminder_cancel", {}), NOW, "Тбилиси") == "Отменяю напоминание."


@pytest.mark.parametrize("text, note", [
    ("напомни мне купить хлеб в семь вечера", "купить хлеб"),
    ("напомни в 23:58 купить хлеб", "купить хлеб"),
    ("напомни завтра в девять утра позвонить маме", "позвонить маме"),
    ("напомни через 5 минут выключить плиту", "выключить плиту"),
    ("поставь напоминание на 9:00 позвонить маме", "позвонить маме"),
])
def test_reminder_text(text, note):
    r = parse(text, NOW)
    assert r.intent == "reminder_set" and r.slots["text"] == note


def test_json_ends_with_newline():
    from sfera_server.app import JsonLine
    body = JsonLine({"ok": True}).body
    assert body.endswith(b"\n") and body.count(b"\n") == 1


@pytest.mark.parametrize("text, bye", [
    ("Отбой.", True), ("Хватит", True), ("Стоп", True), ("Всё, спасибо!", True), ("Спасибо", True),
    ("Спасибо, больше ничего не надо", True), ("До свидания, Сфера", True), ("Пока!", True),
    ("На этом всё", True),
    ("стоп таймер", False), ("пока не ставь будильник", False), ("отмени будильник", False),
    ("спасибо, а какая погода завтра", False),
    # Живой лог: «Отбой» на фоне чужой речи
    ("Это буми подарок. Отбой. Отбой. Я кажется, ты сюда еще доно буду.", True),
    ("Значит, коронируем. Отбой. Примерится выборы никто, конечно, не отменял.", True),
    ("Мы уже едем! Отбой, Сфера", True),
    ("Что значит отбой?", False), ("Во сколько в армии отбой.", False), ("Отбой? Почему?", False),
    ("Я ему говорю. Стоп. А он идёт.", False), ("Поставь таймер на пять минут. Отбой.", False),
])
def test_bye(text, bye):
    r = parse(text, NOW)
    assert (r is not None and r.intent == "bye") == bye


def test_bye_reply():
    from sfera_server.replies import build
    from sfera_server.rules import Parsed
    assert build(Parsed("bye", {"thanks": False}), NOW, "Тбилиси") == "Хорошо, до связи!"
    assert build(Parsed("bye", {"thanks": True}), NOW, "Тбилиси") == "Пожалуйста! Обращайтесь."


@pytest.mark.parametrize("text, intent", [
    ("стоп таймер", "timer_cancel"), ("останови таймер", "timer_cancel"), ("сбрось таймер", "timer_cancel"),
    ("стоп будильник", "alarm_cancel"), ("останови напоминание", "reminder_cancel"),
])
def test_stop_words_cancel(text, intent):
    assert parse(text, NOW).intent == intent


def test_access_key(monkeypatch):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    import sfera_server.app as app_mod
    monkeypatch.setattr(app_mod, "CONFIG", replace(app_mod.CONFIG, key="секрет-123".encode().hex()))
    c = TestClient(app_mod.app)
    key = app_mod.CONFIG.key
    assert c.post("/v1/say", json={"text": "привет"}).status_code == 401
    assert c.post("/v1/say", json={"text": "привет"}, headers={"X-Sfera-Key": "wrong-key"}).status_code == 401
    assert c.get("/v1/audio/abc.pcm").status_code == 401
    assert c.get("/v1/audio/abc.pcm", headers={"X-Sfera-Key": key}).status_code == 404  # ключ верный, файла нет
    h = c.get("/v1/health").json()
    assert set(h) == {"ok", "version"}  # без ключа — без города и пояса
    assert "city" in c.get("/v1/health", headers={"X-Sfera-Key": key}).json()


def test_inline_audio(monkeypatch):
    from fastapi.testclient import TestClient

    import sfera_server.app as app_mod

    class FakeTts:
        def synth(self, text):
            return b"\x01\x00" * 800  # 0,05 с

    monkeypatch.setitem(app_mod._models, "tts", FakeTts())
    monkeypatch.setitem(app_mod._models, "llm", None)
    c = TestClient(app_mod.app)
    # без заголовка — как раньше: JSON и путь к голосу
    j = c.post("/v1/text", json={"text": "сколько сейчас времени"}).json()
    assert j["intent"] == "time" and j["audio"].startswith("/v1/audio/")
    # с заголовком — JSON строкой и сразу PCM
    r = c.post("/v1/text", json={"text": "сколько сейчас времени"}, headers={"X-Sfera-Inline": "1"})
    n = int(r.headers["X-Sfera-Json-Length"])
    head, pcm = r.content[:n], r.content[n:]
    assert head.endswith(b"\n")
    meta = json.loads(head)
    assert meta["intent"] == "time" and meta["audio"] is None and meta["audio_bytes"] == len(pcm) == 1600
    r = c.post("/v1/intent", json={"intent": "timer_left", "seconds": 90}, headers={"X-Sfera-Inline": "1"})
    assert json.loads(r.content[:int(r.headers["X-Sfera-Json-Length"])])["audio_bytes"] == 1600


def test_posix_tz():
    from sfera_server.runtime import posix_tz
    assert posix_tz("Asia/Tbilisi") == "<+04>-4"
    assert posix_tz("Europe/Moscow") == "MSK-3"
    assert posix_tz("Нет/Такого") == ""


def test_settings_api(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import sfera_server.app as app_mod
    from sfera_server import runtime
    from sfera_server.config import CONFIG

    class FakeTts:
        speaker = CONFIG.tts_speaker

        def synth(self, text, speaker=None):
            return b"\x00\x00" * 160

    class FakeLlm:
        model = CONFIG.llm_model

        def models(self):
            return [CONFIG.llm_model, "qwen3.5:9b"]

        def switch(self, m):
            self.model = m

    for k in runtime.EDITABLE:  # вернуть настройки после теста
        monkeypatch.setattr(CONFIG, k, getattr(CONFIG, k))
    monkeypatch.setattr(CONFIG, "models_dir", str(tmp_path))
    monkeypatch.setattr(CONFIG, "key", "")
    monkeypatch.setitem(app_mod._models, "tts", FakeTts())
    monkeypatch.setitem(app_mod._models, "llm", FakeLlm())
    c = TestClient(app_mod.app)

    assert "СФЕРА — настройки" in c.get("/settings").text
    j = c.get("/v1/settings").json()
    assert j["values"]["city"] == CONFIG.city and "qwen3.5:9b" in j["options"]["llm_model"]

    r = c.post("/v1/settings", json={"city": "Москва", "tz": "Europe/Moscow", "tts_speaker": "baya",
                                     "llm_model": "qwen3.5:9b"})
    assert r.status_code == 200, r.text
    assert set(r.json()["changed"]) == {"город", "часовой пояс", "голос", "модель LLM"}
    assert app_mod._models["tts"].speaker == "baya"
    saved = json.loads((tmp_path / "settings.json").read_text())
    assert saved["city"] == "Москва" and saved["tz"] == "Europe/Moscow"
    # часовой пояс уходит плате в каждом ответе
    assert c.post("/v1/text", json={"text": "сколько сейчас времени"}).json()["tz"] == "MSK-3"

    assert c.post("/v1/settings", json={"tz": "Луна/Море"}).status_code == 400
    assert c.post("/v1/settings", json={"llm_model": "нет-такой"}).status_code == 400
    assert c.post("/v1/settings", json={"tts_speaker": "robot"}).status_code == 400
    assert c.post("/v1/settings/preview", json={"speaker": "aidar"}).headers["content-type"] == "audio/wav"


def test_local_model_switch(monkeypatch, tmp_path):
    import time

    from fastapi.testclient import TestClient

    import sfera_server.app as app_mod
    from sfera_server import runtime
    from sfera_server.config import CONFIG

    class FakeLlm:
        def __init__(self):
            self.model, self.log = "gemma4:12b", []

        def models(self):
            return ["gemma4:12b", "qwen3.5:9b"]

        def switch(self, m):
            self.log.append(("switch", m))
            self.model = m

        def warm(self, wanted):
            self.log.append(("warm", self.model))

        def unload(self):
            self.log.append(("unload", self.model))

    def log(n):  # модель загружается и выгружается в фоне
        for _ in range(100):
            if len(llm.log) >= n:
                break
            time.sleep(0.01)
        time.sleep(0.02)
        return llm.log

    for k in runtime.EDITABLE + runtime.FLAGS:
        monkeypatch.setattr(CONFIG, k, getattr(CONFIG, k))
    monkeypatch.setattr(CONFIG, "llm_model", "gemma4:12b")
    monkeypatch.setattr(CONFIG, "llm_enabled", True)
    monkeypatch.setattr(CONFIG, "models_dir", str(tmp_path))
    monkeypatch.setattr(CONFIG, "key", "")
    llm = FakeLlm()
    monkeypatch.setitem(app_mod._models, "llm", llm)
    c = TestClient(app_mod.app)

    assert c.get("/v1/settings").json()["values"]["llm_enabled"] is True
    # выключить и заодно выбрать другую: выгружается та, что была в памяти
    r = c.post("/v1/settings", json={"llm_enabled": False, "llm_model": "qwen3.5:9b"})
    assert set(r.json()["changed"]) == {"локальная модель", "модель LLM"}
    assert log(1) == [("unload", "gemma4:12b")] and llm.model == "qwen3.5:9b"
    assert json.loads((tmp_path / "settings.json").read_text())["llm_enabled"] is False
    assert "qwen3.5:9b" in c.get("/v1/settings").json()["options"]["llm_model"]
    # после перезапуска сервера остаётся выключенной
    CONFIG.llm_enabled = True
    runtime.load()
    assert CONFIG.llm_enabled is False
    # смена модели у выключенной ничего не загружает
    c.post("/v1/settings", json={"llm_model": "gemma4:12b"})
    assert len(log(2)) == 1 and llm.model == "gemma4:12b"
    c.post("/v1/settings", json={"llm_enabled": True})
    assert log(2)[-1] == ("warm", "gemma4:12b")
    assert c.post("/v1/settings", json={"llm_enabled": "нет"}).status_code == 400

    # то же из бота Telegram
    assert app_mod.BOT._set("llm выкл") == "Готово: локальная модель выключена."
    assert app_mod.BOT._set("llm выкл") == "Локальная модель уже выключена."
    assert "gemma4:12b — выключена" in app_mod.BOT._settings()
    assert app_mod.BOT._set("llm вкл") == "Готово: локальная модель включена."


def test_settings_need_key(monkeypatch):
    from fastapi.testclient import TestClient

    import sfera_server.app as app_mod
    from dataclasses import replace
    monkeypatch.setattr(app_mod, "CONFIG", replace(app_mod.CONFIG, key="k123"))
    c = TestClient(app_mod.app)
    assert c.get("/settings").status_code == 200  # страница без данных
    assert c.get("/v1/settings").status_code == 401
    assert c.post("/v1/settings", json={"city": "X"}).status_code == 401


@pytest.mark.parametrize("text, intent", [
    ("отложи", "alarm_snooze"),
    ("отложи будильник", "alarm_snooze"),
    ("выключи", "bye"),
    ("замолчи", "bye"),
    ("стоп", "bye"),
])
def test_ringing_controls(text, intent):
    assert p(text)[0] == intent


def test_stop_words_not_bye_with_object():
    assert p("выключи будильник")[0] == "alarm_cancel"
    assert p("выключи свет") is None or p("выключи свет")[0] != "bye"


@pytest.mark.parametrize("text", ["обнови прошивку", "обновись", "проверь обновления", "есть обновления",
                                  "обнови себя"])
def test_update_check(text):
    assert p(text)[0] == "update_check"


def test_update_not_hijacked():
    assert p("обнови будильник на семь")[0] != "update_check"
