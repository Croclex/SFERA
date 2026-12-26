"""Бот Telegram без сети: поддельный HTTP-клиент записывает запросы."""

import pytest

from sfera_server import telegram


class FakeResponse:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class FakeClient:
    def __init__(self):
        self.sent = []

    def post(self, url, json=None, timeout=None):
        if url.endswith("/sendMessage"):
            self.sent.append((json["chat_id"], json["text"]))
        return FakeResponse({"ok": True, "result": {}})


ADMIN = 4242


@pytest.fixture
def bot(monkeypatch):
    values = {"city": "Батуми", "tz": "Asia/Tbilisi", "tts_speaker": "xenia", "stt_model": "small",
              "llm_model": "gemma4:12b", "cloud_model": "", "llm_enabled": True, "cloud_enabled": False}
    options = {"tts_speaker": ["xenia", "baya"], "stt_model": ["small", "medium"]}

    def settings_set(new):
        for k, v in new.items():
            if k == "tts_speaker" and v not in options["tts_speaker"]:
                raise ValueError(f"нет голоса «{v}»")
        changed = [k for k, v in new.items() if values[k] != v]
        values.update(new)
        return changed

    b = telegram.Bot(lambda: (dict(values), options), settings_set, client=FakeClient())
    b.token, b.admin = "123:abc", ADMIN  # без configure(): опрос Telegram не запускается
    monkeypatch.setattr(b, "notify", b.send)  # синхронно, без потоков
    b.values = values
    return b


def test_without_admin_bot_tells_user_id(bot):
    bot.admin = 0
    reply = bot.handle(777, "/start")
    assert "777" in reply and "Администратор" in reply


def test_strangers_are_ignored(bot):
    assert bot.handle(777, "/settings") is None
    assert bot.handle(777, "/update") is None
    assert bot.board.pending == ""


def test_settings_list(bot):
    reply = bot.handle(ADMIN, "/settings")
    assert "Батуми" in reply and "xenia" in reply and "не используется" in reply


def test_set_city(bot):
    reply = bot.handle(ADMIN, "/set город Тбилиси")
    assert "Тбилиси" in reply and bot.values["city"] == "Тбилиси"


def test_set_rejects_bad_value(bot):
    reply = bot.handle(ADMIN, "/set голос robot")
    assert "Не получилось" in reply and bot.values["tts_speaker"] == "xenia"


def test_set_without_value_shows_options(bot):
    reply = bot.handle(ADMIN, "/set голос")
    assert "baya" in reply


def test_set_cloud_off(bot):
    bot.values.update(cloud_model="gemini-2.5-flash", cloud_enabled=True)
    bot.handle(ADMIN, "/set облако нет")
    assert bot.values["cloud_model"] == "gemini-2.5-flash" and bot.values["cloud_enabled"] is False


def test_set_unknown_name_shows_help(bot):
    assert "/set город" in bot.handle(ADMIN, "/set яркость 5")


def test_unknown_command(bot):
    assert "/update" in bot.handle(ADMIN, "/dance")


def test_online_message(bot):
    assert bot.board_poll({"online": True, "version": "0.0.10", "ip": "192.168.100.50"}) == {}
    assert bot._client.sent[-1] == (ADMIN, "СФЕРА на связи!\nПрошивка 0.0.10, IP 192.168.100.50.")


def test_regular_poll_is_silent(bot):
    bot.board_poll({"version": "0.0.10"})
    assert bot._client.sent == []
    assert "на связи" in bot.handle(ADMIN, "/status")


def test_update_command_reaches_board_once(bot):
    bot.board_poll({"version": "0.0.10"})
    assert "GitHub" in bot.handle(ADMIN, "/update")
    assert bot.board_poll({"version": "0.0.10"}) == {"cmd": "update"}
    assert bot.board_poll({"version": "0.0.10"}) == {}
    bot.board_poll({"version": "0.0.10", "report": "Нашла новую версию v0.0.11, обновляюсь."})
    assert bot._client.sent[-1][1].startswith("Нашла новую версию")
    # после перезагрузки — уже новая версия
    bot.board_poll({"online": True, "version": "0.0.11"})
    assert bot._client.sent[-1][1] == "СФЕРА на связи! Обновилась: 0.0.10 → 0.0.11."



# --- /aec ---------------------------------------------------------------------

OK_AEC = {"on": True, "delay_ms": 62, "quality": 0.71, "erle_db": 13.1, "state": "ok", "error": ""}


def test_aec_status(bot):
    assert bot.handle(ADMIN, "/aec") == "Колонка не на связи."
    bot.board_poll({"version": "0.0.14", "aec": OK_AEC})
    text = bot.handle(ADMIN, "/aec")
    assert "включено" in text and "62 мс" in text and "71%" in text and "13.1 дБ" in text


def test_aec_calibration_result_sent_to_chat(bot):
    bot.board_poll({"version": "0.0.14", "aec": OK_AEC})
    assert "тишина" in bot.handle(ADMIN, "/aec замер")
    # колонка забирает команду; в этом же отчёте — ещё старое состояние
    assert bot.board_poll({"version": "0.0.14", "aec": OK_AEC})["cmd"] == "aec_cal"
    bot.board_poll({"version": "0.0.14", "aec": {**OK_AEC, "state": "measuring"}})
    assert bot._client.sent == []
    bot.board_poll({"version": "0.0.14", "aec": {**OK_AEC, "delay_ms": 70, "quality": 0.77}})
    assert bot._client.sent[-1][1].startswith("Замер готов.") and "70 мс" in bot._client.sent[-1][1]
    bot.board_poll({"version": "0.0.14", "aec": OK_AEC})
    assert len(bot._client.sent) == 1  # результат — один раз


def test_aec_failed_calibration(bot):
    bot.board_poll({"version": "0.0.14", "aec": OK_AEC})
    bot.handle(ADMIN, "/aec замер")
    bot.board_poll({"version": "0.0.14", "aec": OK_AEC})
    bot.board_poll({"version": "0.0.14", "aec": {**OK_AEC, "state": "failed", "error": "микрофон не слышит динамик"}})
    assert bot._client.sent[-1][1] == "Замер не удался: микрофон не слышит динамик. Подавление эха — как было."


def test_aec_off_and_delay(bot):
    bot.board_poll({"version": "0.0.14", "aec": OK_AEC})
    bot.handle(ADMIN, "/aec выкл")
    assert bot.board_poll({"version": "0.0.14", "aec": OK_AEC})["cmd"] == "aec_off"
    bot.board_poll({"version": "0.0.14", "aec": {**OK_AEC, "on": False}})
    assert "выключено" in bot._client.sent[-1][1]
    assert "целое число" in bot.handle(ADMIN, "/aec задержка abc")
    assert "от 0 до 300" in bot.handle(ADMIN, "/aec задержка 999")
    bot.handle(ADMIN, "/aec задержка 40")
    assert bot.board_poll({"version": "0.0.14"}) == {"cmd": "aec_delay", "value": 40, "next": 2}
    assert "Не понял" in bot.handle(ADMIN, "/aec громче")

def test_update_while_offline_waits(bot):
    assert "не на связи" in bot.handle(ADMIN, "/update")
    assert bot.board_poll({"version": "0.0.10"}) == {"cmd": "update"}


def test_group_chats_ignored(bot):
    bot._on_message({"text": "/settings", "chat": {"id": -100, "type": "group"}, "from": {"id": ADMIN}})
    assert bot._client.sent == []


# --- Страница настроек и /v1/board ------------------------------------------

from fastapi.testclient import TestClient  # noqa: E402

from sfera_server import app as server  # noqa: E402

TOKEN = "123456789:AAEexampleexampleexampleexample_x"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(server.CONFIG, "key", "")
    monkeypatch.setattr(server.CONFIG, "models_dir", str(tmp_path))
    monkeypatch.setattr(server.CONFIG, "tg_token", "")
    monkeypatch.setattr(server.CONFIG, "tg_admin", 0)
    monkeypatch.setattr(server, "_models", {"tts": None, "stt": None, "llm": None, "cloud": None})
    bot = telegram.Bot(server._settings_view, server.apply_settings, client=FakeClient())
    monkeypatch.setattr(bot, "configure", lambda token, admin: setattr(bot, "configured", (token, admin)))
    monkeypatch.setattr(bot, "notify", bot.send)
    monkeypatch.setattr(server, "BOT", bot)
    return TestClient(server.app)


def test_token_saved_but_never_returned(client):
    r = client.post("/v1/settings", json={"tg_token": TOKEN, "tg_admin": "4242"})
    assert r.status_code == 200 and "токен бота" in r.json()["changed"]
    assert server.BOT.configured == (TOKEN, 4242)
    page = client.get("/v1/settings").text
    assert TOKEN not in page and '"token_set":true' in page
    # пустое поле — токен не меняется
    assert client.post("/v1/settings", json={"tg_token": "", "tg_admin": "4242"}).json()["changed"] == []
    assert server.CONFIG.tg_token == TOKEN


def test_token_clear(client):
    client.post("/v1/settings", json={"tg_token": TOKEN})
    assert client.post("/v1/settings", json={"tg_token_clear": True}).json()["changed"] == ["бот выключен"]
    assert server.CONFIG.tg_token == ""


def test_bad_token_and_admin_rejected_before_other_changes(client):
    city = server.CONFIG.city
    r = client.post("/v1/settings", json={"tg_token": "<script>", "city": "Тбилиси"})
    assert r.status_code == 400 and server.CONFIG.city == city
    assert client.post("/v1/settings", json={"tg_admin": "abc"}).status_code == 400


def test_board_endpoint(client):
    server.BOT.token, server.BOT.admin = TOKEN, 4242
    assert client.post("/v1/board", json={"online": True, "version": "0.0.11", "ip": "10.0.0.5"}).json() == {}
    assert server.BOT._client.sent[-1][1].startswith("СФЕРА на связи!")
    server.BOT.handle(4242, "/update")
    assert client.post("/v1/board", json={"version": "0.0.11"}).json() == {"cmd": "update"}


# --- Подавление эха: страница настроек ↔ колонка ---------------------------------

def test_aec_command_needs_board_online(client):
    r = client.post("/v1/aec", json={"action": "cal"})
    assert r.status_code == 409


def test_aec_calibration_roundtrip(client):
    board = {"version": "0.0.14", "aec": {"on": False, "delay_ms": -1, "state": "idle", "error": ""}}
    assert client.post("/v1/board", json=board).json() == {}
    # страница открыта — колонка опрашивает чаще
    view = client.get("/v1/aec").json()
    assert view["online"] and view["aec"]["delay_ms"] == -1 and not view["pending"]
    assert client.post("/v1/board", json=board).json() == {"next": 2}
    # кнопка «Замерить задержку»: команда уходит один раз
    assert client.post("/v1/aec", json={"action": "cal"}).json() == {"ok": True}
    assert client.get("/v1/aec").json()["pending"]
    assert client.post("/v1/board", json=board).json() == {"cmd": "aec_cal", "next": 2}
    assert client.post("/v1/board", json=board).json() == {"next": 2}
    done = {**board, "aec": {"on": True, "delay_ms": 42, "quality": 0.8, "erle_db": 15.2, "state": "ok"}}
    client.post("/v1/board", json=done)
    a = client.get("/v1/aec").json()["aec"]
    assert a["on"] and a["delay_ms"] == 42 and a["state"] == "ok"


def test_aec_manual_delay_validated(client):
    client.post("/v1/board", json={"version": "0.0.14"})
    assert client.post("/v1/aec", json={"action": "delay", "delay_ms": 999}).status_code == 400
    assert client.post("/v1/aec", json={"action": "delay", "delay_ms": "40"}).status_code == 400
    assert client.post("/v1/aec", json={"action": "boom"}).status_code == 400
    assert client.post("/v1/aec", json={"action": "delay", "delay_ms": 40}).status_code == 200
    assert client.post("/v1/board", json={"version": "0.0.14"}).json()["cmd"] == "aec_delay"


def test_update_command_wins_over_aec(client):
    server.BOT.token, server.BOT.admin = TOKEN, 4242
    client.post("/v1/board", json={"version": "0.0.14"})
    client.post("/v1/aec", json={"action": "off"})
    server.BOT.handle(4242, "/update")
    assert client.post("/v1/board", json={"version": "0.0.14"}).json()["cmd"] == "update"
    assert client.post("/v1/board", json={"version": "0.0.14"}).json()["cmd"] == "aec_off"


def test_aec_state_from_board_is_sanitized(client):
    client.post("/v1/board", json={"version": "0.0.14", "aec": {"state": "<img>", "delay_ms": "x", "error": "e" * 500,
                                                                  "extra": 1}})
    a = client.get("/v1/aec").json()["aec"]
    assert a["state"] == "idle" and a["delay_ms"] is None and len(a["error"]) == 120 and "extra" not in a
