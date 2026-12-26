"""Облачная LLM (Gemini): запрос, ответ, повтор без thinkingBudget и
переход на локальную модель, когда облако не ответило."""

import json
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from sfera_server import app as server
from sfera_server import cloud
from sfera_server.dialog import Dialog
from sfera_server.rules import Parsed

PCM = (np.sin(np.arange(1600) / 5) * 8000).astype("<i2").tobytes()


class Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def answer(j: dict) -> Resp:
    return Resp(200, {"candidates": [{"content": {"parts": [{"text": json.dumps(j, ensure_ascii=False)}]}}]})


def test_schema_is_gemini_flavoured():
    s = cloud.GEMINI_SCHEMA
    assert s["type"] == "OBJECT" and s["required"] == ["intent"]
    assert s["properties"]["hour"] == {"type": "INTEGER", "nullable": True}
    assert s["properties"]["intent"]["type"] == "STRING" and "answer" in s["properties"]["intent"]["enum"]


def test_ask_sends_prompt_history_and_key_in_header(monkeypatch):
    sent = []

    def post(url, headers, timeout, json):
        sent.append((url, headers, json))
        return answer({"intent": "answer", "answer": "Семьдесят шесть лет."})

    monkeypatch.setattr(cloud.httpx, "post", post)
    hist = [{"role": "user", "content": "кто такой эйнштейн"}, {"role": "assistant", "content": "{}"}]
    j = cloud.Gemini("K", 10).ask("gemini-x", "сколько ему было лет", hist)
    assert j == {"intent": "answer", "answer": "Семьдесят шесть лет."}
    url, headers, body = sent[0]
    assert url.endswith("/models/gemini-x:generateContent") and "K" not in url
    assert headers == {"x-goog-api-key": "K"}
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]
    assert body["contents"][-1]["parts"][0]["text"] == "сколько ему было лет"
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}


def test_thinking_setting_falls_back_and_is_remembered(monkeypatch):
    sent = []

    def post(url, headers, timeout, json):
        tc = json["generationConfig"].get("thinkingConfig")
        sent.append(tc)
        if tc:  # модель не принимает ни один способ выключить «рассуждения»
            return Resp(400, {"error": {"message": "Request contains an invalid argument."}})
        return answer({"intent": "none"})

    monkeypatch.setattr(cloud.httpx, "post", post)
    g = cloud.Gemini("K", 10)
    assert g.ask("gemini-pro", "привет") == {"intent": "none"}
    assert g.ask("gemini-pro", "привет") == {"intent": "none"}
    assert sent == [{"thinkingLevel": "minimal"}, {"thinkingBudget": 0}, None, None]


def test_old_models_start_with_thinking_budget(monkeypatch):
    sent = []

    def post(url, headers, timeout, json):
        sent.append(json["generationConfig"].get("thinkingConfig"))
        return answer({"intent": "none"})

    monkeypatch.setattr(cloud.httpx, "post", post)
    g = cloud.Gemini("K", 10)
    g.ask("gemini-2.5-flash", "привет")
    g.ask("gemini-3.5-flash-lite", "привет")
    assert sent == [{"thinkingBudget": 0}, {"thinkingLevel": "minimal"}]


def test_quota_error_gives_none(monkeypatch):
    monkeypatch.setattr(cloud.httpx, "post",
                        lambda url, headers, timeout, json: Resp(429, {"error": {"message": "Quota exceeded"}}))
    assert cloud.Gemini("K", 10).ask("gemini-x", "привет") is None


def test_models_lists_only_text_gemini(monkeypatch):
    models = [
        {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-2.5-flash-preview-tts", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-embedding-001", "supportedGenerationMethods": ["embedContent"]},
        {"name": "models/gemma-3-27b-it", "supportedGenerationMethods": ["generateContent"]},
    ]
    monkeypatch.setattr(cloud.httpx, "get", lambda url, headers, timeout, params: Resp(200, {"models": models}))
    assert cloud.Gemini("K", 10).models() == ["gemini-2.5-flash"]
    assert cloud.Gemini("", 10).models() == []


class FakeTts:
    def synth(self, text):
        return PCM


class FakeCloud:
    def __init__(self, reply, delay=0.0):
        self.reply, self.calls, self.delay = reply, [], delay

    def ask(self, model, text, history=None):
        self.calls.append(model)
        time.sleep(self.delay)
        return self.reply

    def models(self):
        return ["gemini-2.5-flash", "gemini-old"]

    def check(self, model):
        return "HTTP 404: no longer available to new users" if model == "gemini-old" else ""


class FakeLlm:
    def __init__(self, delay=0.0):
        self.calls, self.delay = 0, delay

    def parse(self, text, now, history=None):
        self.calls += 1
        time.sleep(self.delay)
        return Parsed("answer", {"answer": "Локально."})

    def models(self):
        return ["gemma4:12b"]


@pytest.fixture
def setup(monkeypatch):
    def make(cloud_reply, cloud_model="gemini-2.5-flash", cloud_delay=0.0, local_delay=0.0):
        monkeypatch.setattr(server.CONFIG, "key", "")
        monkeypatch.setattr(server.CONFIG, "cloud_model", cloud_model)
        monkeypatch.setattr(server.CONFIG, "cloud_enabled", True)
        monkeypatch.setattr(server.CONFIG, "cloud_hedge", 0.1)
        c, llm = FakeCloud(cloud_reply, cloud_delay), FakeLlm(local_delay)
        monkeypatch.setattr(server, "_models", {"tts": FakeTts(), "stt": None, "llm": llm, "cloud": c})
        monkeypatch.setattr(server, "DIALOG", Dialog(300, 6))
        return TestClient(server.app), c, llm
    return make


def test_cloud_answers_first(setup):
    client, c, llm = setup({"intent": "answer", "answer": "Из облака."})
    j = client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()
    assert j["reply"] == "Из облака." and c.calls == ["gemini-2.5-flash"] and llm.calls == 0
    assert j["timing_ms"]["llm_cloud"] <= j["timing_ms"]["llm"]


def test_falls_back_to_local_when_cloud_fails(setup):
    client, c, llm = setup(None)
    j = client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()
    assert j["reply"] == "Локально." and c.calls and llm.calls == 1


def test_slow_cloud_loses_to_local(setup):
    client, c, llm = setup({"intent": "answer", "answer": "Из облака."}, cloud_delay=1.0, local_delay=0.1)
    t0 = time.time()
    j = client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()
    assert j["reply"] == "Локально." and llm.calls == 1
    assert time.time() - t0 < 0.8  # не ждали облако
    assert "llm_cloud" not in j["timing_ms"]


def test_slow_cloud_still_wins_if_local_is_slower(setup):
    client, c, llm = setup({"intent": "answer", "answer": "Из облака."}, cloud_delay=0.3, local_delay=2.0)
    t0 = time.time()
    j = client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()
    assert j["reply"] == "Из облака." and llm.calls == 1  # локальную запустили, но облако успело
    assert time.time() - t0 < 1.5


def test_fast_cloud_does_not_start_local(setup):
    client, c, llm = setup({"intent": "answer", "answer": "Из облака."}, cloud_delay=0.02)
    assert client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()["reply"] == "Из облака."
    assert llm.calls == 0


def test_no_cloud_model_means_local_only(setup):
    client, c, llm = setup({"intent": "answer", "answer": "Из облака."}, cloud_model="")
    assert client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()["reply"] == "Локально."
    assert c.calls == []


def test_settings_offer_and_validate_cloud_models(setup, monkeypatch, tmp_path):
    client, _, _ = setup(None, cloud_model="")
    monkeypatch.setattr(server.CONFIG, "models_dir", str(tmp_path))
    j = client.get("/v1/settings").json()
    assert j["options"]["cloud_model"] == ["gemini-2.5-flash", "gemini-old"] and j["cloud_key"] is True
    assert client.post("/v1/settings", json={"cloud_model": "gpt-5"}).status_code == 400
    r = client.post("/v1/settings", json={"cloud_model": "gemini-old"})  # в списке, но не отвечает
    assert r.status_code == 400 and "no longer available" in r.json()["detail"]
    assert server.CONFIG.cloud_model == ""
    r = client.post("/v1/settings", json={"cloud_model": "gemini-2.5-flash"}).json()
    assert r["values"]["cloud_model"] == "gemini-2.5-flash" and r["values"]["cloud_enabled"] is True


def test_cloud_model_switch(setup, monkeypatch, tmp_path):
    from sfera_server import runtime
    client, c, llm = setup({"intent": "answer", "answer": "Из облака."}, cloud_model="")
    monkeypatch.setattr(server.CONFIG, "models_dir", str(tmp_path))

    def post(**kw):
        return client.post("/v1/settings", json=kw)

    assert client.get("/v1/settings").json()["values"]["cloud_enabled"] is False  # не выбрана
    assert post(cloud_enabled=False).json()["changed"] == []
    assert post(cloud_enabled=True).status_code == 400  # включать нечего
    assert post(cloud_enabled=True, cloud_model="gemini-2.5-flash").json()["changed"] == ["облачная модель"]
    # выключили — выбор остаётся, отвечает локальная
    j = post(cloud_enabled=False).json()
    assert j["values"]["cloud_enabled"] is False and j["values"]["cloud_model"] == "gemini-2.5-flash"
    assert client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()["reply"] == "Локально."
    assert c.calls == [] and client.get("/v1/settings").json()["values"]["cloud_enabled"] is False
    # после перезапуска сервера остаётся выключенной
    server.CONFIG.cloud_enabled = True
    runtime.load()
    assert server.CONFIG.cloud_enabled is False
    # бот: включить прежнюю, выключить, выбрать (и тем самым включить)
    assert server.BOT._set("облако вкл") == "Готово: облачная модель включена."
    assert client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()["reply"] == "Из облака."
    assert server.BOT._set("облако нет") == "Готово: облачная модель выключена."
    assert "gemini-2.5-flash — выключена" in server.BOT._settings()
    assert server.BOT._set("облако gemini-2.5-flash") == "Готово: облачная модель — gemini-2.5-flash."
    assert client.get("/v1/settings").json()["values"]["cloud_enabled"] is True
    # прежнее «не использовать» (пустая модель) тоже выключает
    assert post(cloud_model="").json()["values"]["cloud_model"] == "gemini-2.5-flash"
    assert server.CONFIG.cloud_enabled is False
    # модель перестала отвечать, пока была выключена, — сказать при включении
    monkeypatch.setattr(server.CONFIG, "cloud_model", "gemini-old")
    assert "no longer available" in post(cloud_enabled=True).json()["detail"]
    monkeypatch.setitem(server._models, "cloud", None)
    assert "SFERA_GEMINI_KEY" in post(cloud_enabled=True).json()["detail"]


def test_unavailable_model_is_hidden_after_404(monkeypatch):
    models = [{"name": f"models/{n}", "supportedGenerationMethods": ["generateContent"]}
              for n in ("gemini-2.5-flash-lite", "gemini-3.5-flash-lite")]
    monkeypatch.setattr(cloud.httpx, "get", lambda url, headers, timeout, params: Resp(200, {"models": models}))

    def post(url, headers, timeout, json):
        if "2.5" in url:
            return Resp(404, {"error": {"message": "This model is no longer available to new users."}})
        return answer({"intent": "answer", "answer": "Девять часов."})

    monkeypatch.setattr(cloud.httpx, "post", post)
    g = cloud.Gemini("K", 10)
    assert g.check("gemini-2.5-flash-lite") == "HTTP 404: This model is no longer available to new users."
    assert g.check("gemini-3.5-flash-lite") == ""
    assert g.models() == ["gemini-3.5-flash-lite"]


def test_local_model_switched_off(setup, monkeypatch):
    client, c, llm = setup(None)  # облако ответило ошибкой, запасной модели нет
    monkeypatch.setattr(server.CONFIG, "llm_enabled", False)
    j = client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()
    assert j["intent"] == "none" and c.calls and llm.calls == 0
    # без обеих моделей команды по правилам работают
    monkeypatch.setattr(server.CONFIG, "cloud_model", "")
    assert client.post("/v1/text", json={"text": "кто такой Эйнштейн"}).json()["intent"] == "none" and llm.calls == 0
    assert client.post("/v1/text", json={"text": "таймер на пять минут"}).json()["intent"] == "timer_set"
