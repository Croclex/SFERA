"""«Сколько осталось», «Какие у меня напоминания»: данные присылает плата."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from sfera_server import app as server
from sfera_server import clarify, second
from sfera_server.rules import parse

NOW = datetime(2026, 12, 30, 11, 46)


@pytest.mark.parametrize("text, intent", [
    ("Сколько осталось?", "left"),
    ("Сколько времени осталось?", "left"),
    ("Сколько ещё осталось?", "left"),
    ("Сколько осталось до таймера?", "timer_left"),
    ("Сколько на таймере осталось?", "timer_left"),
    ("Сколько времени осталось до ближайшего напоминания?", "reminder_left"),
    ("Сколько до напоминания?", "reminder_left"),
    ("Когда следующее напоминание?", "reminder_left"),
    ("Скажи, пожалуйста, можешь ли ты высчитывать время до следующего напоминания?", "reminder_left"),
    ("Какие у меня напоминания?", "reminder_list"),
    ("Есть напоминания?", "reminder_list"),
    # прежнее не сломано
    ("Сколько времени?", "time"),
    ("Какие будильники стоят?", "alarm_list"),
    ("Отмени напоминания.", "reminder_cancel"),
    ("Поставь напоминание через пять минут выключить плиту", "reminder_set"),
    ("Напоминание на завтра в девять утра, какие документы взять", "reminder_set"),
    ("Поставь таймер", "none"),
])
def test_rules(text, intent):
    assert parse(text, NOW).intent == intent


@pytest.mark.parametrize("text", ["Сколько дней осталось до Нового года?", "Сколько осталось жить динозаврам?"])
def test_other_questions(text):
    assert parse(text, NOW) is None


def test_cancel_plural_is_one():
    assert parse("Отмени напоминания", NOW).slots == {}


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setattr(server.CONFIG, "key", "")
    monkeypatch.setattr(server, "_models", {"tts": type("T", (), {"synth": lambda s, t: b"\0\0"})(), "stt": None, "llm": None})
    c = TestClient(server.app)
    return lambda **body: c.post("/v1/intent", json=body).json()["reply"]


def test_left_replies(ask):
    assert ask(intent="left", timer=65, reminder=600, text="выключить плиту", alarm=9) == \
        "Таймер прозвенит через одну минуту пять секунд. Напоминание через десять минут: выключить плиту."
    assert ask(intent="left", alarm=3600) == "Будильник прозвенит через час."
    assert ask(intent="left") == "Таймер не запущен, напоминаний тоже нет."
    assert ask(intent="reminder_left", timer=65, reminder=30, text="напоминание") == "Напоминание через тридцать секунд."
    assert ask(intent="reminder_left", timer=65) == "Напоминаний нет."


def test_list_replies(ask):
    tea = {"hour": 11, "minute": 47, "day": "today", "text": "сделать чай"}
    bread = {"hour": 9, "minute": 0, "day": "tomorrow", "text": "купить хлеб"}
    assert ask(intent="reminder_list", total=0, reminders=[]) == "Напоминаний нет."
    assert ask(intent="reminder_list", total=1, reminders=[tea]) == \
        "Одно напоминание, сегодня в одиннадцать часов сорок семь минут: сделать чай."
    assert ask(intent="reminder_list", total=4, reminders=[tea, bread]) == \
        "Напоминания. Сегодня в одиннадцать часов сорок семь минут: сделать чай. Завтра в девять часов: купить хлеб. И ещё два."


def test_phrase_waits_for_board(monkeypatch):
    from sfera_server.replies import build
    for t in ("Сколько осталось?", "Сколько до таймера?", "Сколько до напоминания?", "Какие у меня напоминания?"):
        assert build(parse(t, NOW), NOW, "Батуми") is None


@pytest.mark.parametrize("text, note", [("Ммм.", ""), ("Эээ...", ""), ("Хм", ""), ("Ммм, выключить плиту", "выключить плиту")])
def test_mumble(text, note):
    pending = {"intent": "reminder_set", "ask": "text", "slots": {"hour": 13, "minute": 49, "day": "today", "second": 47}}
    p = clarify.answer(pending, text, NOW)
    assert p.intent == "reminder_set" and p.slots["text"] == note


def test_second_hears_time():
    assert second.command("Только время.", "Сколько времени?", NOW).intent == "time"
