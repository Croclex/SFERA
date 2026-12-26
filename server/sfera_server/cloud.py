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

from .llm import SCHEMA, system

API = "https://generativelanguage.googleapis.com/v1beta"
# Модели, которые не годятся для текстового ответа в JSON
_SKIP = ("tts", "image", "embedding", "live", "audio", "robotics", "computer-use", "aqa", "native", "transcribe",
         "banana", "customtools")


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

# Как выключить «рассуждения» (иначе ответ дольше на секунды, у gemini-3.5-flash
# на десятки): по порядку, до первого варианта, который модель примет
_THINK = ({"thinkingLevel": "minimal"}, {"thinkingBudget": 0}, None)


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
        # Как выключать «рассуждения» у каждой модели (_THINK): найденный
        # вариант запоминается, чтобы не повторять отклонённые запросы
        self._think: dict[str, int] = {}
        # Модели из списка Google, которые на деле не отвечают по этому ключу
        # («no longer available to new users» и т. п.): из списка убираются
        self._broken: set[str] = set()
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
        except Exception as e:
            print(f"[Gemini] список моделей: {e}", flush=True)
        return [m for m in self._models if m not in self._broken]

    def _body(self, text: str, history: list[dict] | None, think: dict | None) -> dict:
        gen = {"temperature": 0, "responseMimeType": "application/json", "responseSchema": GEMINI_SCHEMA}
        if think:
            gen["thinkingConfig"] = think
        return {
            "systemInstruction": {"parts": [{"text": system()}]},
            "contents": [*_history(history), {"role": "user", "parts": [{"text": text}]}],
            "generationConfig": gen,
        }

    def _call(self, model: str, text: str, history: list[dict] | None) -> tuple[dict | None, str]:
        """Запрос к модели: (ответ, "") или (None, текст ошибки)."""
        url = f"{API}/models/{model}:generateContent"
        try:
            # Gemini 3 и новее: thinkingLevel; 2.x: thinkingBudget 0. Отклонила
            # с 400 (Google не всегда пишет почему) — следующий вариант
            i = self._think.get(model, 1 if model.startswith(("gemini-1", "gemini-2")) else 0)
            while True:
                r = httpx.post(url, headers=self._headers(), timeout=self.timeout,
                               json=self._body(text, history, _THINK[i]))
                if r.status_code != 400 or i + 1 == len(_THINK):
                    break
                i += 1
            if r.status_code < 400:
                self._think[model] = i
            if r.status_code >= 400:
                # 429 — кончился бесплатный лимит; текст ошибки Google короткий и без ключа
                try:
                    msg = r.json().get("error", {}).get("message", "")
                except ValueError:
                    msg = ""
                if r.status_code in (403, 404):
                    self._broken.add(model)
                return None, f"HTTP {r.status_code}: {msg or r.text[:200]}"
            parts = r.json()["candidates"][0]["content"]["parts"]
            return json.loads("".join(p.get("text", "") for p in parts if not p.get("thought"))), ""
        except httpx.TimeoutException:
            return None, f"не ответила за {self.timeout:.0f} с"
        except Exception as e:
            return None, f"{type(e).__name__}: {e}"

    def ask(self, model: str, text: str, history: list[dict] | None = None) -> dict | None:
        if not self.key or not model:
            return None
        j, err = self._call(model, text, history)
        if err:
            print(f"[Gemini] {model}: {err}", flush=True)
        return j

    def check(self, model: str) -> str:
        """Пробный запрос перед выбором модели: "" — отвечает, иначе причина."""
        if not self.key:
            return "нет ключа Gemini"
        _, err = self._call(model, "который час", None)
        if err:
            print(f"[Gemini] проверка {model}: {err}", flush=True)
        return err
