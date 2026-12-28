"""Интернет-радио: фразы, выбор станции, выравнивание громкости, API."""

import json
from datetime import datetime

import numpy as np
import pytest
from fastapi.testclient import TestClient

from sfera_server import app as server
from sfera_server import mulaw, radio, runtime
from sfera_server.dialog import Dialog
from sfera_server.rules import parse

NOW = datetime(2026, 12, 6, 14, 25)


@pytest.fixture(autouse=True)
def fresh_radio(monkeypatch, tmp_path):
    """Каждый тест — со стартовым списком, без сети и без записи в models/."""
    monkeypatch.setattr(radio, "STATIONS", [dict(s) for s in radio.DEFAULT_STATIONS])
    monkeypatch.setattr(radio, "LAST", "")
    monkeypatch.setattr(radio, "_extra", {})
    monkeypatch.setattr(server.CONFIG, "models_dir", str(tmp_path))

    def no_network(*a, **k):
        raise RuntimeError("сеть в тестах не нужна")
    monkeypatch.setattr(radio, "_api", no_network)


def intent(text):
    r = parse(text, NOW)
    return r.intent if r else None


@pytest.mark.parametrize("text, want", [
    ("включи радио маяк", "Маяк"),
    ("Включи радио «Маяк»", "Маяк"),
    ("поставь Европу плюс", "Европа Плюс"),
    ("включи русское радио", "Русское Радио"),
    ("включи наше радио", "Наше Радио"),
    ("включи ретро фм", "Ретро FM"),
    ("радио шансон", "Радио Шансон"),
    ("включи дорожное радио", "Дорожное радио"),
    ("включи ди фм", "DFM"),
    ("включи джаз", "Instrumental Jazz"),
    ("поставь вести фм пожалуйста", "Вести FM"),
])
def test_station_by_name(text, want):
    p = parse(text, NOW)
    assert p.intent == "radio_play"
    st = radio.choose(p.intent, p.slots["query"], p.slots["text"])
    assert st and st["name"] == want


@pytest.mark.parametrize("text, want", [
    ("выключи радио", "radio_stop"),
    ("останови радио", "radio_stop"),
    ("Выключите радио, пожалуйста.", "radio_stop"),
    ("Выключай радио", "radio_stop"),
    ("Выключить радио.", "radio_stop"),
    ("Вы ключи радио", "radio_stop"),
    ("Выключи радиум.", "radio_stop"),
    ("Включи радиум", "radio_play"),
    ("Что такое радиум", None),
    ("Включи радиоприемник", "radio_play"),
    ("следующая станция", "radio_next"),
    ("переключи радио", "radio_next"),
    ("включи радио", "radio_play"),
    ("включи музыку", "music_resume"),   # не радио: PLAY Bluetooth-колонки
    ("поставь радио на паузу", "music_pause"),
    ("включи свет", None),
    ("сделай радио громче", "volume_up"),
    ("стоп", "bye"),
])
def test_radio_intents(text, want):
    assert intent(text) == want


def test_glued_station_name(monkeypatch):
    """Живой лог: «Включи радио Бизнес ФМ» → «Ключи радиобизнеса фамилия»."""
    p = parse("Включи радиомаяк.", NOW)
    assert radio.choose(p.intent, p.slots["query"], p.slots["text"])["name"] == "Маяк"
    asked = []
    found = {"id": "b", "name": "Бизнес FM", "url": "http://x"}

    def search(q, limit=8):
        asked.append(q)
        return [found] if q == "бизнес" else []
    monkeypatch.setattr(radio, "search", search)
    p = parse("Ключи радиобизнеса фамилия.", NOW)
    assert radio.choose(p.intent, p.slots["query"], p.slots["text"]) == found
    assert asked == ["бизнеса", "бизнес"]


def test_cut_verb_is_not_a_station(monkeypatch):
    """Whisper теряет начало слова: «Ключи радио» — не станция «Ключи»."""
    for text in ("Ключи радио.", "В ключи радио"):
        p = parse(text, NOW)
        assert (p.intent, p.slots["query"]) == ("radio_play", "")
    p = parse("Ключи радио Маяк", NOW)
    assert p.intent == "radio_play" and p.slots["query"] == "маяк"
    # Радио только что играло — это «Выключи»
    monkeypatch.setattr(radio, "_heard_at", radio.time.monotonic())
    assert intent("Ключи радио.") == "radio_stop"
    assert intent("Ключи радио Маяк") == "radio_play"
    assert intent("Включи радио") == "radio_play"
    radio.stopped()
    assert intent("Ключи радио.") == "radio_play"


def test_plain_radio_plays_last_or_first():
    assert radio.choose("radio_play", "", "включи радио")["name"] == "Европа Плюс"
    radio.remember(radio.match("маяк"))
    assert radio.choose("radio_play", "", "включи радио")["name"] == "Маяк"


def test_next_station_cycles():
    radio.LAST = radio.STATIONS[-1]["id"]
    assert radio.choose("radio_next", "", "")["id"] == radio.STATIONS[0]["id"]


def test_unknown_station_searched_in_catalog(monkeypatch):
    found = {"id": "abc", "name": "Jazz Radio Paris", "url": "http://x/stream"}
    monkeypatch.setattr(radio, "search", lambda q, limit=8: [found] if "париж" in q else [])
    p = parse("включи радио джаз париж", NOW)
    # «джаз» есть в списке — выбирается своя станция, каталог не нужен
    assert radio.choose(p.intent, p.slots["query"], p.slots["text"])["name"] == "Instrumental Jazz"
    p = parse("включи радио париж", NOW)
    st = radio.choose(p.intent, p.slots["query"], p.slots["text"])
    assert st == found
    radio.remember(st)
    assert radio.lookup("abc") == found  # найденную станцию поток узнает по id
    assert radio.choose("radio_play", "радиостанция которой нет", "") is None


def test_auto_keys_for_added_station():
    st = {"id": "x", "name": "Радио Монте-Карло"}
    assert radio.match("включи монте карло", [st]) is st
    assert radio.match("включи маяк", [st]) is None


def test_leveler_evens_out_loudness():
    lv = radio.Leveler()
    loud = (np.sin(np.arange(16000) / 3) * 30000).astype(np.int16)
    for _ in range(20):
        out = lv(loud)
    assert np.sqrt(np.mean(out.astype(float) ** 2)) < 6000
    lv = radio.Leveler()
    quiet = (np.sin(np.arange(16000) / 3) * 500).astype(np.int16)
    for _ in range(80):
        out = lv(quiet)
    assert np.sqrt(np.mean(out.astype(float) ** 2)) > 1500
    assert np.abs(out.astype(int)).max() <= 30000


def test_settings_roundtrip(tmp_path):
    radio.STATIONS = [radio.sanitize({"id": radio.DEFAULT_STATIONS[8]["id"], "name": "Маяк"}),
                      radio.sanitize({"id": "u1", "name": "Своя станция", "url": "http://x/s"})]
    radio.LAST = "u1"
    runtime.save()
    data = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    radio.STATIONS, radio.LAST = [], ""
    radio.load(data)
    assert [s["name"] for s in radio.STATIONS] == ["Маяк", "Своя станция"]
    assert radio.STATIONS[0]["keys"] == [["маяк"]]  # стартовой станции вернулись её названия
    assert radio.LAST == "u1"


class FakeTts:
    speaker = "xenia"

    def synth(self, text, speaker=None):
        return b"\x00\x00" * 160


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(server.CONFIG, "key", "")
    monkeypatch.setattr(server, "_models", {"tts": FakeTts(), "stt": None, "llm": None})
    monkeypatch.setattr(server, "DIALOG", Dialog(300, 6))
    return TestClient(server.app)


def test_text_turns_radio_on(client):
    j = client.post("/v1/text", json={"text": "включи радио маяк"}).json()
    assert j["intent"] == "radio_play"
    assert j["reply"] == "Включаю радио Маяк."
    assert j["slots"]["name"] == "Маяк"
    assert j["slots"]["stream"] == "/v1/radio/stream?id=9614aa8d-0601-11e8-ae97-52543be04c81"
    assert "say" not in j["slots"] and "text" not in j["slots"]
    assert radio.LAST == "9614aa8d-0601-11e8-ae97-52543be04c81"


def test_text_station_not_found(client, monkeypatch):
    monkeypatch.setattr(radio, "search", lambda q, limit=8: [])
    j = client.post("/v1/text", json={"text": "включи радио абракадабра"}).json()
    assert j["intent"] == "radio_play" and "stream" not in j["slots"]
    assert j["reply"] == "Не нашла радиостанцию абракадабра."


def test_stream_endpoint(client, monkeypatch):
    monkeypatch.setattr(radio, "resolve", lambda st: "http://station/stream")
    seen = {}

    def fake_stream(url, client_id="", container=None):
        seen["url"], seen["container"] = url, container
        yield mulaw.encode(b"\x10\x00" * 1600)
        yield mulaw.encode(b"\x20\x00" * 1600)
    monkeypatch.setattr(radio, "stream", fake_stream)
    monkeypatch.setattr(radio, "_open", lambda url: f"opened {url}")
    r = client.get("/v1/radio/stream", params={"id": radio.DEFAULT_STATIONS[0]["id"]})
    assert r.status_code == 200
    assert r.headers["x-sfera-audio"] == "mulaw"
    assert len(r.content) == 3200 and seen["url"] == "http://station/stream"
    assert seen["container"] == "opened http://station/stream"


def test_stations_api(client):
    j = client.get("/v1/radio/stations").json()
    assert len(j["stations"]) == len(radio.DEFAULT_STATIONS)
    new = j["stations"][:2] + [{"id": "u1", "name": "Своя", "url": "https://x/s"}]
    j = client.post("/v1/radio/stations", json={"stations": new}).json()
    assert [s["name"] for s in j["stations"]] == [new[0]["name"], new[1]["name"], "Своя"]
    assert client.post("/v1/radio/stations", json={"stations": [{"id": ""}]}).status_code == 400


def test_dead_station_is_502_not_empty_stream(client, monkeypatch):
    st = dict(radio.DEFAULT_STATIONS[0], url="http://saved/stream")
    monkeypatch.setattr(radio, "lookup", lambda sid: st)
    monkeypatch.setattr(radio, "resolve", lambda s: "http://fresh/stream")
    tried = []

    def dead(url):
        tried.append(url)
        raise OSError("Server returned 404 Not Found")
    monkeypatch.setattr(radio, "_open", dead)
    r = client.get("/v1/radio/stream", params={"id": st["id"]})
    assert r.status_code == 502 and "не отвечает" in r.json()["detail"]
    assert tried == ["http://fresh/stream", "http://saved/stream"]


def test_saved_url_used_when_fresh_is_dead(monkeypatch):
    monkeypatch.setattr(radio, "resolve", lambda s: "http://fresh/stream")
    monkeypatch.setattr(radio, "_open", lambda url: (_ for _ in ()).throw(OSError("404")) if "fresh" in url else url)
    assert radio.open_station({"id": "x", "url": "http://saved/stream"}) == ("http://saved/stream", "http://saved/stream")


@pytest.mark.parametrize("text", ["Включи радиумоя.", "Включи радиумояк.", "Включи радио моя.", "Ключи радиумоя.", "Включи радиомаяк."])
def test_mayak_misheard(text):
    p = parse(text, datetime(2026, 12, 28, 18, 45))
    assert p.intent == "radio_play" and radio.choose(p.intent, p.slots["query"], p.slots["text"])["name"] == "Маяк"


def test_my_is_not_mayak():
    p = parse("Включи моя радио", datetime(2026, 12, 28, 18, 45))
    assert "маяк" not in p.slots["query"]
