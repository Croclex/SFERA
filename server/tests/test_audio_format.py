"""Формат голоса в ответе и фразы в запросе: PCM по умолчанию, µ-law по заголовку."""

import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from sfera_server import app as server
from sfera_server import mulaw

PCM = (np.sin(np.arange(1600) / 5) * 8000).astype("<i2").tobytes()


class FakeTts:
    def synth(self, text):
        return PCM


class FakeStt:
    def __init__(self):
        self.got = None

    def transcribe(self, pcm):
        self.got = pcm
        return "сколько времени"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(server.CONFIG, "key", "")
    stt = FakeStt()
    monkeypatch.setattr(server, "_models", {"tts": FakeTts(), "stt": stt, "llm": None})
    c = TestClient(server.app)  # без with: модели не загружаются
    c.stt = stt
    return c


def split(resp):
    n = int(resp.headers["X-Sfera-Json-Length"])
    return json.loads(resp.content[:n]), resp.content[n:]


def test_inline_pcm_by_default(client):
    r = client.post("/v1/say", json={"text": "привет"}, headers={"X-Sfera-Inline": "1"})
    head, audio = split(r)
    assert r.headers["X-Sfera-Audio"] == "pcm"
    assert audio == PCM and head["audio_bytes"] == len(PCM)


def test_inline_mulaw_on_request(client):
    r = client.post("/v1/say", json={"text": "привет"},
                    headers={"X-Sfera-Inline": "1", "X-Sfera-Accept-Audio": "mulaw"})
    head, audio = split(r)
    assert r.headers["X-Sfera-Audio"] == "mulaw"
    assert audio == mulaw.encode(PCM) and head["audio_bytes"] == len(PCM) // 2
    assert head["audio_ms"] == 100  # длительность — по исходному PCM


def test_intent_mulaw(client):
    r = client.post("/v1/intent", json={"intent": "time"},
                    headers={"X-Sfera-Inline": "1", "X-Sfera-Accept-Audio": "mulaw"})
    assert r.headers["X-Sfera-Audio"] == "mulaw"


def test_utterance_mulaw_body_decoded(client):
    body = mulaw.encode(PCM)
    r = client.post("/v1/utterance", content=body,
                    headers={"Content-Type": "audio/basic", "X-Sfera-Inline": "1", "X-Sfera-Accept-Audio": "mulaw"})
    assert r.status_code == 200
    assert client.stt.got == mulaw.decode(body)


def test_utterance_pcm_body_unchanged(client):
    r = client.post("/v1/utterance", content=PCM, headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 200 and client.stt.got == PCM
