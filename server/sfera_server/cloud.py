"""Облачная LLM: Google Gemini (AI Studio) по API-ключу.

Тот же промпт и та же схема ответа, что у локальной модели (llm.py), — код
дальше не различает, кто ответил. Если облако не ответило (нет сети, кончился
бесплатный лимит, 5xx), сервер отвечает локальной моделью из Ollama.

Внимание: в облако уходят распознанная фраза и память разговора.
"""

import json
import threading
import time

import httpx

from .llm import SCHEMA, SYSTEM

API = "https://generativelanguage.googleapis.com/v1beta"
# Модели, которые не годятся для текстового ответа в JSON
_SKIP = ("tts", "image", "embedding", "live", "audio", "robotics", "computer-use", "aqa", "native")


def _gemini_schema(s: dict) -> dict:
    """JSON Schema → схема Gemini (подмножество OpenAPI): ["integer", "null"]
    превращается в INTEGER с nullable."""
    out: dict = {}
    t = s.get("type")
    if isinstance(t, list):
        rest = [x for x in t if x != "null"]
        out["nullable"] = "null" in t
        t = rest[0] if rest else "string"
    if t:
        out["type"] = t.upper()
    if "enum" in s:
        out["enum"] = list(s["enum"])
    if "properties" in s:
        out["properties"] = {k: _gemini_schema(v) for k, v in s["properties"].items()}
    if "required" in s:
        out["required"] = list(s["required"])
    return out


GEMINI_SCHEMA = _gemini_schema(SCHEMA)


def _history(history: list[dict] | None) -> list[dict]:
    """Реплики в формате Ollama/OpenAI → contents Gemini (assistant → model)."""
    return [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
            for m in history or [] if m.get("content")]


class Gemini:
    def __init__(self, key: str, timeout: float) -> None:
        self.key = key
        self.timeout = timeout
        self._models: list[str] = []
        self._models_at = 0.0
        # Модели, которые не дают выключить «рассуждения» (thinkingBudget 0
        # отклоняется с 400): им запрос уходит без этой настройки
        self._must_think: set[str] = set()
        self._lock = threading.Lock()

    def _headers(self) -> dict:
        return {"x-goog-api-key": self.key}

    def models(self) -> list[str]:
        """Модели Gemini, доступные по ключу (кэш на час)."""
        if not self.key:
            return []
        with self._lock:
            if self._models and time.time() - self._models_at < 3600:
                return self._models
        try:
            names, token = [], ""
            for _ in range(5):
                r = httpx.get(f"{API}/models", headers=self._headers(), timeout=5,
                              params={"pageSize": 1000, **({"pageToken": token} if token else {})})
                r.raise_for_status()
                j = r.json()
                for m in j.get("models", []):
                    name = m.get("name", "").removeprefix("models/")
                    if (name.startswith("gemini") and "generateContent" in m.get("supportedGenerationMethods", [])
                            and not any(s in name for s in _SKIP)):
                        names.append(name)
                token = j.get("nextPageToken", "")
                if not token:
                    break
            with self._lock:
                self._models, self._models_at = sorted(set(names)), time.time()
                return self._models
        except Exception as e:
            print(f"[Gemini] список моделей: {e}", flush=True)
            return self._models

    def _body(self, text: str, history: list[dict] | None, think: bool) -> dict:
        gen = {"temperature": 0, "responseMimeType": "application/json", "responseSchema": GEMINI_SCHEMA}
        if not think:
            # Без «рассуждений»: иначе ответ дольше на секунды
            gen["thinkingConfig"] = {"thinkingBudget": 0}
        return {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [*_history(history), {"role": "user", "parts": [{"text": text}]}],
            "generationConfig": gen,
        }

    def ask(self, model: str, text: str, history: list[dict] | None = None) -> dict | None:
        if not self.key or not model:
            return None
        url = f"{API}/models/{model}:generateContent"
        try:
            think = model in self._must_think
            r = httpx.post(url, headers=self._headers(), timeout=self.timeout, json=self._body(text, history, think))
            if r.status_code == 400 and not think and "think" in r.text.lower():
                self._must_think.add(model)
                r = httpx.post(url, headers=self._headers(), timeout=self.timeout,
                               json=self._body(text, history, True))
            if r.status_code >= 400:
                # 429 — кончился бесплатный лимит; текст ошибки Google короткий и без ключа
                msg = r.json().get("error", {}).get("message", r.text[:200]) if r.text.startswith("{") else r.text[:200]
                print(f"[Gemini] {model}: HTTP {r.status_code}: {msg}", flush=True)
                return None
            parts = r.json()["candidates"][0]["content"]["parts"]
            return json.loads("".join(p.get("text", "") for p in parts if not p.get("thought")))
        except Exception as e:
            print(f"[Gemini] {model}: ошибка: {type(e).__name__}: {e}", flush=True)
            return None
