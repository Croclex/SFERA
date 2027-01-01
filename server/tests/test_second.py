"""Второе прослушивание непонятой короткой фразы."""

from datetime import datetime

import pytest

from sfera_server import app as server
from sfera_server import radio, second
from sfera_server.dialog import Dialog
from sfera_server.rules import Parsed

NOW = datetime(2026, 12, 28, 16, 27)
PCM = b"\0\0" * 16000 * 2


@pytest.mark.parametrize("first, again, intent", [
    ("Нави прошивку.", "Обнови прошивку.", "update_check"),
    ("Нажми клей.", "Нажми плей.", "music_button"),
    ("Кутлючи радио.", "Включи радио.", "radio_play"),
    ("Ключи один маяк.", "Включи радио Маяк.", "radio_play"),
    ("Ключи один маяк.", "Включи радиомаяк.", "radio_play"),
    ("Лючий радиумоя.", "Включи радио моя.", "radio_play"),
    ("Ключи русский радио.", "Включи радио русское.", "radio_play"),
    ("Любералл из Куньи.", "Нажми плей.", None),  # не похоже на расслышанное
    ("Нажми клей.", "Выключи радио. Нажми плей.", None),  # повтор подсказки
    ("Ключи разен.", "Включи радио разен.", None),  # такой станции нет
    ("Лючи радио.", "Выключи радио.", None),  # радио не играет
    ("Выключи район.", "Выключи радио.", "radio_stop"),  # «выключи» слышно оба раза
    ("Какие установлены будиотип?", "Какие установлены будильники?", "alarm_list"),
    ("Какие у меня будет льники?", "Какие у меня будильники?", "alarm_list"),
    ("Расскажи анекдот.", "Какие установлены будильники?", None),  # не похоже
    ("Поставь будет Нил.", "Поставь будильник.", None),  # ставить по догадке нельзя
    ("Поставь на генчоз.", "Поставь таймер на пять минут.", None),  # не из этих команд
])
def test_command(monkeypatch, first, again, intent):
    monkeypatch.setattr(radio, "_heard_at", 0.0)
    p = second.command(first, again, NOW)
    assert (p.intent if p else None) == intent


def test_stop_only_while_playing(monkeypatch):
    monkeypatch.setattr(radio, "heard_recently", lambda: True)
    assert second.command("Лючи радио.", "Выключи радио.", NOW).intent == "radio_stop"


def test_worth():
    assert second.worth("Нажми клей.", 2)
    assert not second.worth("", 2)
    assert not second.worth("Нажми клей.", 9)
    assert not second.worth("Расскажи мне что-нибудь интересное про Эйнштейна", 3)


@pytest.fixture
def ears(monkeypatch):
    class Stt:
        prompt, again, prompts = "Обычная.", "Нажми плей.", []

        def transcribe(self, pcm, prompt=""):
            self.prompts.append(prompt)
            if isinstance(self.again, Exception):
                raise self.again
            return self.again

    stt = Stt()
    stt.prompts = []
    monkeypatch.setattr(server, "_models", {"stt": stt})
    monkeypatch.setattr(server, "DIALOG", Dialog(300, 6))
    monkeypatch.setattr(server, "ask_llm", lambda text, timing: timing.update(llm=7) or Parsed("answer", {"answer": "Да."}))
    return stt


def test_command_beats_llm(ears):
    parsed, timing = server.understand("Нажми клей.", PCM)
    assert parsed.intent == "music_button" and "stt2" in timing
    assert ears.prompts == [f"Обычная. {second.HINT}"]


@pytest.mark.parametrize("again", ["Кто такой Пушкин?", RuntimeError("сломался")])
def test_otherwise_llm(ears, again):
    ears.again = again
    parsed, timing = server.understand("Кто такой Пушкин?", PCM)
    assert parsed.intent == "answer" and timing["llm"] == 7


def test_not_needed(ears):
    assert server.understand("Который час?", PCM)[0].intent == "time"
    server.understand("Нажми клей.")  # фраза пришла текстом
    server.DIALOG.ask({"ask": "time", "intent": "alarm_set", "slots": {}}, "На какое время?")
    server.understand("Нажми клей.", PCM)  # колонка ждёт ответ на вопрос
    assert ears.prompts == []
