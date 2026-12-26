"""Короткая память разговора для LLM.

Без неё каждая фраза уходила в LLM отдельно, и на «Сколько ему было лет?»
после «Кто такой Эйнштейн?» модель не знала, о ком речь. Сервер держит
последние пары «фраза пользователя — ответ колонки» и передаёт их LLM
перед новой фразой. История забывается после паузы (SFERA_DIALOG_TTL,
по умолчанию 5 минут) и на прощание («Отбой», «всё, спасибо»).

Колонка одна, поэтому история общая на сервер.
"""

import json
import threading
import time
from collections import deque

from .rates import INTENTS


class Dialog:
    def __init__(self, ttl_s: float = 300, max_turns: int = 6) -> None:
        self.ttl_s = ttl_s
        self.turns: deque = deque(maxlen=max(1, max_turns) * 2)
        # Вопросы о курсах подряд (намерение, слоты): к ним относится «а как
        # изменилась цена?». Разговор ушёл на другое — забываются
        self._quotes: deque = deque(maxlen=2)
        self.last = 0.0
        self._lock = threading.Lock()

    def history(self, now: float | None = None) -> list[dict]:
        """Сообщения для LLM ({role, content}); пусто, если пауза дольше ttl."""
        now = time.time() if now is None else now
        with self._lock:
            if self.turns and now - self.last > self.ttl_s:
                self.turns.clear()
            return list(self.turns)

    def quotes(self, now: float | None = None) -> list[tuple[str, dict]]:
        now = time.time() if now is None else now
        with self._lock:
            return [] if now - self.last > self.ttl_s else list(self._quotes)

    def add(self, user: str, intent: str, reply: str | None, now: float | None = None,
            slots: dict | None = None) -> None:
        """Запомнить пару. Ответ — в том же виде, в каком LLM отвечает сама
        (JSON с намерением), чтобы история не сбивала её с формата."""
        now = time.time() if now is None else now
        with self._lock:
            if self.turns and now - self.last > self.ttl_s:
                self.turns.clear()
                self._quotes.clear()
            self.turns.append({"role": "user", "content": user})
            self.turns.append({"role": "assistant",
                               "content": json.dumps({"intent": intent, "answer": reply or ""}, ensure_ascii=False)})
            if intent in INTENTS:
                self._quotes.append((intent, dict(slots or {})))
            else:
                self._quotes.clear()
            self.last = now

    def clear(self) -> None:
        with self._lock:
            self.turns.clear()
            self._quotes.clear()
