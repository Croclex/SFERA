"""Уточняющие вопросы: колонка помнит, что спросила, и понимает ответ."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from sfera_server import app as server
from sfera_server import clarify, dialog
from sfera_server.dialog import Dialog
from sfera_server.rules import Parsed

NOW = datetime(2026, 12, 26, 14, 20)


class FakeLlm:
    def __init__(self):
        self.asked = []

    def parse(self, text, now, history=None):
        self.asked.append(text)
        return Parsed("answer", {"answer": "Из нейросети."}) if "эйнштейн" in text.lower() else Parsed("none")


@pytest.fixture
def say(monkeypatch):
    llm = FakeLlm()
    monkeypatch.setattr(server.CONFIG, "key", "")
    monkeypatch.setattr(type(server.CONFIG), "now", lambda self: NOW)
    monkeypatch.setattr(server, "_models", {"tts": type("T", (), {"synth": lambda s, t: b"\0\0"})(), "stt": None, "llm": llm})
    monkeypatch.setattr(server, "DIALOG", Dialog(300, 6))
    c = TestClient(server.app)

    def f(text):
        r = c.post("/v1/text", json={"text": text}).json()
        return r["intent"], r["reply"], r["slots"]
    f.llm, f.client = llm, c
    return f


def talk(say, *phrases):
    return [say(p) for p in phrases][-1]


def test_from_log(say):
    assert say("Установи напоминание.")[:2] == ("none", "Когда напомнить?")
    assert say("Через 5 минут.")[:2] == ("none", "О чём напомнить?")  # плата ещё ничего не ставит
    assert say("Выключить плиту") == ("reminder_set", "Напомню сегодня в четырнадцать часов двадцать пять минут: "
                                      "выключить плиту.", {"hour": 14, "minute": 25, "day": "today", "text": "выключить плиту"})
    assert say.llm.asked == []


@pytest.mark.parametrize("when, slots", [
    ("Через пять минут", (14, 25, "today")), ("Пять минут", (14, 25, "today")), ("В семь вечера", (19, 0, "today")),
    ("Семь вечера", (19, 0, "today")), ("Завтра в девять", (9, 0, "tomorrow")), ("Завтра девять утра", (9, 0, "tomorrow")),
    ("19:30", (19, 30, "today")), ("На семь тридцать", (7, 30, "tomorrow")), ("Через полчаса", (14, 50, "today")),
    ("Без пятнадцати восемь", (7, 45, "tomorrow")), ("Через час", (15, 20, "today")), ("В полночь", (0, 0, "tomorrow")),
])
def test_time_answers(say, when, slots):
    intent, _, s = talk(say, "Поставь будильник", when)
    assert intent == "alarm_set" and (s["hour"], s["minute"], s["day"]) == slots


def test_reminder_text_known_before_time(say):
    assert say("Напомни купить хлеб")[1] == "Когда напомнить?"
    assert say("В семь вечера")[2]["text"] == "купить хлеб"
    # И наоборот: время с текстом в одном ответе
    assert talk(say, "Поставь напоминание", "Через десять минут позвонить маме")[2]["text"] == "позвонить маме"


@pytest.mark.parametrize("text, note", [
    ("Проверить погоду", "проверить погоду"), ("Выключить радио", "выключить радио"), ("Про таблетки", "таблетки"),
    ("О том, что надо забрать посылку", "забрать посылку"), ("Стирка", "стирка"),
    ("Просто так", "напоминание"), ("Неважно", "напоминание")])
def test_note_answers(say, text, note):
    intent, reply, s = talk(say, "Напомни через пять минут", text)
    assert intent == "reminder_set" and s["text"] == note
    assert reply.endswith("минут." if note == "напоминание" else f": {note}.")


@pytest.mark.parametrize("text, sec", [("На пять минут", 300), ("Пять", 300), ("5.", 300), ("Полтора часа", 5400), ("30 секунд", 30)])
def test_timer_answers(say, text, sec):
    assert talk(say, "Поставь таймер", text)[2] == {"seconds": sec}


@pytest.mark.parametrize("start", ["Поставь напоминание", "Поставь будильник", "Поставь таймер", "Напомни через час"])
def test_other_command_or_cancel(say, start):
    assert talk(say, start, "Отмена")[:2] == ("cancelled", "Хорошо, не буду.")
    for no in ("Не надо", "Ладно, не надо", "Ой, нет, я передумал", "Не надо напоминать", "Нет, спасибо"):
        assert talk(say, start, no)[0] == "cancelled"
    assert talk(say, start, "Который час?")[0] == "time"
    assert say("Через пять минут")[0] == "none"  # о вопросе уже забыли
    assert talk(say, start, "Выключи радио")[0] == "radio_stop"
    assert talk(say, start, "Кто такой Эйнштейн?")[1] == "Из нейросети."
    assert talk(say, start, "Отбой")[0] == "bye"
    assert say("Через пять минут")[0] == "none"


@pytest.mark.parametrize("heard", ["Без две минуты.", "Без двух минут", "Через две минуты", "Тбилис две минуты.",
                                   "В две минуты", "Пес две минуты"])
def test_misheard_in(say, heard):  # живой лог: Whisper услышал «Без» вместо «Через»
    say("Установи напоминание")
    assert say(heard)[1] == "О чём напомнить?"
    assert talk(say, "Стирка")[2] == {"hour": 14, "minute": 22, "day": "today", "text": "стирка"}


def test_fix_does_not_touch_real_times(say):
    assert talk(say, "Поставь будильник", "Без часа")[2]["hour"] == 15
    assert talk(say, "Поставь будильник", "В час")[2]["minute"] == 0
    assert talk(say, "Поставь будильник", "В пять минут седьмого")[0] == "none"  # не «через пять минут»
    assert talk(say, "Поставь будильник", "Завтра в пять часов")[2]["day"] == "tomorrow"


def test_whisper_hint(say, monkeypatch):
    got = []
    stt = type("S", (), {"transcribe": lambda self, pcm, prompt="": got.append(prompt) or "Через две минуты"})()
    monkeypatch.setitem(server._models, "stt", stt)
    send = lambda: say.client.post("/v1/utterance", content=b"\0\0" * 16000)  # noqa: E731
    say("Поставь напоминание")
    send()  # «Через две минуты» → «О чём напомнить?» — тут подсказка обычная
    send()
    say("Поставь таймер")
    send()
    assert ["Когда напомнить" in p for p in got] == [True, False, False] and "таймер" in got[2] and not got[1]


def test_llm_understood_as_timer(say, monkeypatch):
    monkeypatch.setattr(say.llm, "parse", lambda *a, **k: Parsed("timer_set", {"seconds": 120}))
    assert talk(say, "Установи напоминание", "Бес дье минуты")[1] == "О чём напомнить?"
    say("Отмена")
    assert talk(say, "Поставь будильник", "Бес дье минуты")[::2] == \
        ("alarm_set", {"hour": 14, "minute": 22, "day": "today"})
    assert talk(say, "Поставь будильник", "Лучше таймер на пару минут")[0] == "timer_set"


def test_board_is_told_about_question(say):
    ask = lambda t: say.client.post("/v1/text", json={"text": t}).json()["ask"]  # noqa: E731
    assert ask("Поставь будильник") and ask("Бим бом")  # не поняла — всё ещё ждёт
    assert not ask("Отмена") and not ask("Который час")
    ask("Поставь будильник")
    say.client.post("/v1/dialog/end")  # «Стоп», который узнала плата
    assert not ask("Бим бом")


def test_question_is_repeated(say):
    say("Поставь напоминание")
    assert say("Угу")[1] == "Когда напомнить?"
    assert say("Повтори")[1] == "Когда напомнить?"
    assert say("Бим бим бом")[1] == "Не поняла. Повторите, пожалуйста."
    say.client.post("/v1/say", json={"text": "Таймер закончился."})  # плата заговорила сама
    assert say("Через пять минут")[1] == "О чём напомнить?"


def test_question_expires():
    d = Dialog()
    d.ask({"intent": "alarm_set"}, "На какое время?", now=100)
    assert d.pending(now=100 + dialog.PENDING_S) and not d.pending(now=101 + dialog.PENDING_S)


def test_minute_passed_while_asking():
    p = {"intent": "reminder_set", "ask": "text", "slots": {"hour": 14, "minute": 20, "day": "today"}}
    s = clarify.answer(p, "выключить плиту", NOW).slots
    assert s == {"hour": 14, "minute": 20, "second": 10, "day": "today", "text": "выключить плиту"}


def test_in_minutes_keeps_seconds():  # живой лог: «через две минуты» прозвенело через 1:21
    now = datetime(2026, 12, 26, 15, 22, 39)
    p = {"intent": "reminder_set", "ask": "time", "slots": {"text": ""}}
    at = clarify.answer(p, "Через две минуты", now)
    assert at.slots == {"hour": 15, "minute": 24, "second": 39, "day": "today", "text": ""}
    s = clarify.answer(clarify.missing(at), "Выключить плиту", now.replace(second=45)).slots
    assert (s["minute"], s["second"], s["text"]) == (24, 39, "выключить плиту")
    assert "second" not in clarify.answer(p, "В семь вечера", now).slots
    late = clarify.answer(p, "Через две минуты", datetime(2026, 12, 26, 23, 59, 30)).slots
    assert (late["hour"], late["minute"], late["second"], late["day"]) == (0, 1, 30, "tomorrow")


@pytest.mark.parametrize("text", ["Окей.", "Ок", "OK", "Хорошо", "Ну ладно", "Всё понятно", "Ага, ясно", "Окей, Сфера"])
def test_ack_is_silent(say, text):  # живой лог: «Окей» после ответа → «Не поняла»
    say("Который час?")
    assert say(text)[:2] == ("none", None)
    assert say.llm.asked == []
    # Колонка ждёт ответа на свой вопрос — и продолжает ждать
    assert talk(say, "Поставь напоминание", text)[1] is None
    assert talk(say, "Через две минуты", text)[1] is None
    assert say("Выключить плиту")[2]["text"] == "выключить плиту"


def test_ack_does_not_swallow_phrases(say, monkeypatch):
    assert say("Хорошо, а кто такой Эйнштейн?")[1] == "Из нейросети."
    assert say("Не понятно")[1].startswith("Не поняла")
    assert say("Окей, который час?")[0] == "time"
    assert say("Хорошо, спасибо")[0] == "bye"
    # LLM сама спросила — «Хорошо» ей и отвечает
    monkeypatch.setattr(say.llm, "parse", lambda *a, **k: Parsed("answer", {"answer": "Рассказать ещё?"}))
    assert talk(say, "Кто такой Эйнштейн?", "Хорошо")[0] == "answer"


def test_bye_among_other_speech(say):
    assert say("Это буми подарок. Отбой. Отбой. Я кажется, ты сюда буду.")[:2] == ("bye", "Хорошо, до связи!")
    assert say.llm.asked == []
    for start in ("Поставь напоминание", "Напомни через час"):  # и вместо ответа на вопрос
        assert talk(say, start, "Выключить свет надо было. Отбой.")[0] == "bye"
        assert say("Через пять минут")[0] == "none"
