"""Память разговора: LLM видит прошлые реплики, пауза и прощание её стирают."""

import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from sfera_server import app as server
from sfera_server import llm as llm_mod
from sfera_server.dialog import Dialog
from sfera_server.rules import Parsed

PCM = (np.sin(np.arange(1600) / 5) * 8000).astype("<i2").tobytes()


def test_history_keeps_pairs_in_order():
    d = Dialog(ttl_s=300, max_turns=6)
    d.add("кто такой эйнштейн", "answer", "Физик.", now=100)
    h = d.history(now=110)
    assert [m["role"] for m in h] == ["user", "assistant"]
    assert h[0]["content"] == "кто такой эйнштейн"
    assert json.loads(h[1]["content"]) == {"intent": "answer", "answer": "Физик."}


def test_pause_forgets():
    d = Dialog(ttl_s=300, max_turns=6)
    d.add("вопрос", "answer", "ответ", now=100)
    assert d.history(now=399)
    assert d.history(now=401) == []


def test_only_last_turns_kept():
    d = Dialog(ttl_s=300, max_turns=2)
    for i in range(5):
        d.add(f"вопрос {i}", "answer", f"ответ {i}", now=100 + i)
    h = d.history(now=110)
    assert [m["content"] for m in h if m["role"] == "user"] == ["вопрос 3", "вопрос 4"]


def test_ask_sends_history(monkeypatch):
    sent = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": json.dumps({"intent": "answer", "answer": "Семьдесят шесть лет."})}}

    def fake_post(url, timeout, json):
        sent.update(json)
        return Resp()

    monkeypatch.setattr(llm_mod.httpx, "post", fake_post)
    llm = llm_mod.Llm("http://x", "m", 10)
    hist = [{"role": "user", "content": "кто такой эйнштейн"}, {"role": "assistant", "content": "{}"}]
    llm.ask("сколько ему было лет", hist)
    roles = [m["role"] for m in sent["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    assert sent["messages"][-1]["content"] == "сколько ему было лет"


class FakeTts:
    def synth(self, text):
        return PCM


class FakeLlm:
    """Отвечает answer и запоминает, какую историю ему передали."""

    def __init__(self):
        self.histories = []

    def parse(self, text, now, history=None):
        self.histories.append([m["content"] for m in history or []])
        return Parsed("answer", {"answer": f"Ответ на: {text}"})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(server.CONFIG, "key", "")
    llm = FakeLlm()
    monkeypatch.setattr(server, "_models", {"tts": FakeTts(), "stt": None, "llm": llm})
    monkeypatch.setattr(server, "DIALOG", Dialog(300, 6))
    c = TestClient(server.app)
    c.llm = llm
    return c


def test_follow_up_question_sees_previous(client):
    client.post("/v1/text", json={"text": "кто такой Альберт Эйнштейн"})
    client.post("/v1/text", json={"text": "сколько ему было лет"})
    first, second = client.llm.histories
    assert first == []
    assert second[0] == "кто такой Альберт Эйнштейн"
    assert "Ответ на: кто такой Альберт Эйнштейн" in second[1]


def test_rules_answers_are_remembered_too(client):
    client.post("/v1/text", json={"text": "который час"})  # правила, без LLM
    client.post("/v1/text", json={"text": "а сколько ему было лет"})
    assert client.llm.histories[-1][0] == "который час"


def test_bye_keeps_memory(client):
    """«Отбой» заканчивает разговор, но не стирает его: узнал сервер или плата."""
    client.post("/v1/text", json={"text": "кто такой Альберт Эйнштейн"})
    client.post("/v1/text", json={"text": "всё, спасибо"})  # bye
    assert client.post("/v1/dialog/end", json={}).json() == {"ok": True}  # «Отбой» узнала плата
    client.post("/v1/text", json={"text": "сколько ему было лет"})
    assert client.llm.histories[-1][0] == "кто такой Альберт Эйнштейн" and len(client.llm.histories[-1]) == 2


def test_repeat_says_last_reply(client):
    def say(text):
        r = client.post("/v1/text", json={"text": text}).json()
        return r["intent"], r["reply"]
    assert say("Повтори") == ("repeat", "Пока нечего повторять.")
    first = say("кто такой Альберт Эйнштейн")[1]
    for text in ("Повтори", "Повтори последнее о чём мы с тобой говорили.", "Что ты сказала?", "Повтори ещё раз, пожалуйста",
                 "Точный цифр на зои?"):
        assert say(text) == ("repeat", first)
    assert len(client.llm.histories) == 1  # LLM не спрашивали
    assert say("Повтори, кто такой Эйнштейн")[0] == "answer"
