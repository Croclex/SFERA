"""Выдумки Whisper на музыке: вырезаются, а без речи колонка говорит, что
не расслышала из-за шума."""

import pytest
from fastapi.testclient import TestClient

from sfera_server import app as server
from sfera_server.dialog import Dialog
from sfera_server.noise import strip
from tests.test_cloud import FakeTts


@pytest.mark.parametrize("heard", [
    "ПОЗИТИВНАЯ МУЗЫКА", "МУЗЫКА", "СПОКОЙНАЯ МУЗЫКА.", "[музыка]", "(смех)", "♪ ля-ля ♪", "♪",
    "Продолжение следует...", "Субтитры сделал DimaTorzok", "Спасибо за просмотр!",
    "Редактор субтитров А.Синецкая Корректор А.Егорова",
])
def test_pure_hallucination_is_dropped(heard):
    assert strip(heard) == ("", True)


@pytest.mark.parametrize("heard", [
    "Что такое НАТО?", "Сколько лет США?", "СССР распался когда?", "Кто такой Альберт Эйнштейн?", "Угу.",
    "Громкость 7.", "Включи позитивную музыку", "Что такое корректор?", "ок",
])
def test_real_speech_is_kept(heard):
    assert strip(heard)[1] is False


def test_hallucination_cut_from_real_question():
    assert strip("ПОЗИТИВНАЯ МУЗЫКА Какая погода в Батуми?") == ("Какая погода в Батуми", True)
    assert strip("Спасибо за просмотр! Который час?") == ("Который час", True)


@pytest.fixture
def client(monkeypatch):
    class NoLlm:
        def parse(self, text, now, history=None):
            raise AssertionError("шум не должен доходить до LLM")

    monkeypatch.setattr(server.CONFIG, "key", "")
    monkeypatch.setattr(server.CONFIG, "cloud_model", "")
    monkeypatch.setattr(server, "_models", {"tts": FakeTts(), "stt": None, "llm": NoLlm(), "cloud": None})
    monkeypatch.setattr(server, "DIALOG", Dialog(300, 6))
    return TestClient(server.app)


def test_music_only_gets_noise_reply(client):
    j = client.post("/v1/text", json={"text": "ПОЗИТИВНАЯ МУЗЫКА"}).json()
    assert j["intent"] == "none"
    assert j["reply"].startswith("Не расслышала из-за шума")
    assert j["text"] == "ПОЗИТИВНАЯ МУЗЫКА"  # что услышал Whisper — видно в логе


def test_question_after_music_still_answered(client):
    j = client.post("/v1/text", json={"text": "ПОЗИТИВНАЯ МУЗЫКА Который час?"}).json()
    assert j["intent"] == "time"
