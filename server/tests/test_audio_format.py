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


def chunks(data, size=640):
    """Тело кусками, как шлёт колонка во время фразы (Transfer-Encoding: chunked)."""
    for i in range(0, len(data), size):
        yield data[i:i + size]


def test_utterance_chunked_pcm(client):
    r = client.post("/v1/utterance", content=chunks(PCM), headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 200 and client.stt.got == PCM


def test_utterance_chunked_mulaw(client):
    body = mulaw.encode(PCM)
    r = client.post("/v1/utterance", content=chunks(body), headers={"Content-Type": "audio/basic"})
    assert r.status_code == 200 and client.stt.got == mulaw.decode(body)


def test_utterance_too_long_cut_early(client, monkeypatch):
    monkeypatch.setattr(server, "MAX_UTTERANCE_S", 1)
    sent = []

    def endless():
        for _ in range(100):  # 100 × 0,2 с PCM — сервер должен отказать после ~1 с
            sent.append(1)
            yield b"\0" * 6400
    r = client.post("/v1/utterance", content=endless(), headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 413 and client.stt.got is None


def test_utterance_mulaw_limit_counts_bytes(client, monkeypatch):
    monkeypatch.setattr(server, "MAX_UTTERANCE_S", 1)
    body = mulaw.encode(PCM * 9)  # 0,9 с: в µ-law 14 400 байт — меньше предела в 16 000
    r = client.post("/v1/utterance", content=chunks(body), headers={"Content-Type": "audio/basic"})
    assert r.status_code == 200


def test_utterance_client_gone_not_transcribed(client):
    import asyncio

    from starlette.requests import ClientDisconnect

    class Gone:
        headers = {"content-type": "application/octet-stream"}

        async def stream(self):
            yield PCM[:640]
            raise ClientDisconnect()
    assert asyncio.run(server._read_utterance(Gone(), False)) is None
