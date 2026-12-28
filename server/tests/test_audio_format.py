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


# --- Метка конца фразы: распознавание до конца запроса ---

class Board:
    """Запрос колонки, который управляется по шагам: звук, метка, решение платы."""

    def __init__(self, ctype="application/octet-stream", mark=True):
        import asyncio

        from starlette.requests import Request
        self.q = asyncio.Queue()
        headers = [(b"content-type", ctype.encode())] + ([(b"x-sfera-end-mark", b"1")] if mark else [])
        self.request = Request({"type": "http", "method": "POST", "path": "/v1/utterance", "query_string": b"",
                                "headers": headers}, self.q.get)
        self.answer = asyncio.ensure_future(server.utterance(self.request))

    def send(self, data):
        self.q.put_nowait({"type": "http.request", "body": data, "more_body": True})

    def finish(self):
        self.q.put_nowait({"type": "http.request", "body": b"", "more_body": False})

    def hang_up(self):
        self.q.put_nowait({"type": "http.disconnect"})


async def until(cond):
    import asyncio
    async with asyncio.timeout(5):
        while not cond():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("kind", ["pcm", "mulaw"])
def test_end_mark_transcribes_before_request_ends(client, kind):
    import asyncio
    body = mulaw.encode(PCM) if kind == "mulaw" else PCM
    want = mulaw.decode(body) if kind == "mulaw" else PCM

    async def run():
        b = Board("audio/basic" if kind == "mulaw" else "application/octet-stream")
        # метка приходит разрезанной между кусками
        b.send(body + server.END_MARK[:7])
        b.send(server.END_MARK[7:])
        await until(lambda: client.stt.got is not None)  # запрос ещё открыт
        assert client.stt.got == want and not b.answer.done()
        client.stt.got = None
        b.finish()
        out = await b.answer
        assert client.stt.got is None  # второй раз не распознаёт
        assert out["text"] == "сколько времени" and "stt_early" in out["timing_ms"]
    asyncio.run(run())


def test_end_mark_then_hang_up_is_not_answered(client, monkeypatch):
    import asyncio
    understood = []
    monkeypatch.setattr(server, "understand", lambda text, pcm=None: understood.append(text))

    async def run():
        b = Board()
        b.send(PCM + server.END_MARK)
        await until(lambda: client.stt.got is not None)
        b.hang_up()  # команду выполнила плата
        assert (await b.answer).status_code == 499
    asyncio.run(run())
    assert not understood


def test_sound_after_mark_is_transcribed_again(client):
    import asyncio

    async def run():
        b = Board()
        b.send(PCM + server.END_MARK)
        await until(lambda: client.stt.got is not None)
        b.send(PCM)
        b.finish()
        assert "stt_early" not in (await b.answer)["timing_ms"]
        assert client.stt.got == PCM + server.END_MARK + PCM
    asyncio.run(run())


def test_end_mark_ignored_without_header(client):
    r = client.post("/v1/utterance", content=PCM + server.END_MARK)
    assert r.status_code == 200 and client.stt.got == PCM + server.END_MARK


def test_early_stt_error_is_reported(client, monkeypatch):
    import asyncio

    def boom(pcm):
        raise RuntimeError("нет модели")
    monkeypatch.setattr(client.stt, "transcribe", boom)

    async def run():
        b = Board()
        b.send(PCM + server.END_MARK)
        b.finish()
        with pytest.raises(RuntimeError):
            await b.answer
    asyncio.run(run())
