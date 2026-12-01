"""Загрузка модели при запуске: повторы, пока Ollama не поднимется."""

import httpx

from sfera_server.llm import Llm


class Resp:
    def raise_for_status(self):
        pass


def test_warm_retries_until_ollama_up(monkeypatch):
    calls = []

    def post(url, json, timeout):
        calls.append(json)
        if len(calls) < 3:
            raise httpx.ConnectError("ollama ещё не запущена")
        return Resp()

    monkeypatch.setattr(httpx, "post", post)
    llm = Llm("http://localhost:11434", "gemma4:12b", 30, "24h")
    assert llm.warm(attempts=5, pause=0)
    assert len(calls) == 3
    assert calls[-1] == {"model": "gemma4:12b", "keep_alive": "24h"}  # без prompt: только загрузка


def test_warm_gives_up(monkeypatch):
    def post(url, json, timeout):
        raise httpx.ConnectError("нет")

    monkeypatch.setattr(httpx, "post", post)
    assert not Llm("http://x", "m", 30).warm(attempts=2, pause=0)
