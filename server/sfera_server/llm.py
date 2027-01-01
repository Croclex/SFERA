"""Запасной разбор через локальную LLM (Ollama): фразы, которые не поняли
правила, и свободные вопросы.

LLM только извлекает поля (часы, минуты, город…) в строгом JSON по схеме.
Даты и проверку значений делает код, как и для правил.
"""

import json
import time
from datetime import datetime, timedelta

import httpx

from . import crypto, dates, plugins, rates
from .config import CONFIG
from .rules import Parsed, day_for

SYSTEM = """Ты — голосовой ассистент умной колонки «Сфера». Пользователь сказал фразу (распознанную \
автоматически, возможны ошибки). Определи намерение и заполни поля JSON.

Намерения:
- alarm_set: поставить будильник. hour (0–23), minute. Если сказано «через N минут/часов» — \
delay_seconds вместо hour/minute. «утра/дня/вечера/ночи» переведи в 24 часа; без них час понимай буквально.
- timer_set: таймер. seconds — длительность.
- reminder_set: напоминание. text — о чём напомнить, hour/minute или delay_seconds.
- weather: погода. city — город в именительном падеже или null; when: now, today, tomorrow, after_tomorrow.
- clothes: что надеть, как одеться, какую одежду выбрать для улицы. city и when — как у weather.
- umbrella: нужен ли зонт, промокну ли. city и when — как у weather.
- crypto: только вопрос, сколько криптовалюта стоит сейчас или стоила в прошлом. coin — тикер латиницей (BTC, ETH, PEPE), \
coin_name — название по-русски в именительном падеже, currency — usd, eur, rub, gel, uah или try, по умолчанию usd.
- fiat: курс обычной валюты сейчас или в прошлом, перевод суммы (сам курс не называй). currency_from — код ISO (USD, RUB), \
currency — в какую валюту, если названа, иначе null, amount — сумма или null.
Для crypto и fiat date — о какой дате в прошлом вопрос: YYYY-MM-DD, YYYY-MM (месяц) или YYYY (год); о сейчас — null. «Начало 2018 года» — \
2018-01-01, «конец 2018 года» — 2018-12-31. date_to — вторая дата, если названы две. change — true, если спрашивают, насколько изменился курс \
(процент считает код): тогда date — с какого дня, date_to — по какой (null — по сегодня).
- music_play: включить музыку. query — что именно.
- answer: любой другой вопрос или просьба, в том числе о криптовалютах: прогноз, \
стоит ли покупать, кто придумал. answer — короткий ответ по-русски, одно-два предложения, \
без цифр (числа словами), без латиницы, без списков и разметки. Цены и курсы, их изменения и \
сегодняшние новости по памяти не называй: честно скажи, что не знаешь. Показаний датчиков, заряда и состояния \
устройств в доме ты не видишь: не придумывай их и не говори, что о них уже шла речь, а честно скажи, что не знаешь.
- none: фраза бессмысленна или обрывается.

Поле day: today, tomorrow или after_tomorrow, только если день назван явно, иначе null.

Если перед фразой есть прошлые реплики разговора, учитывай их: «ему», «там», «а завтра?», «а сколько ему было лет» относятся к тому, о чём говорили раньше."""


_OWN = """Ещё одно намерение:
- own: вопрос об устройствах, описанных ниже, в том числе расслышанный с ошибками. query — этот же вопрос целиком, \
исправленный и понятный без прошлых реплик, по возможности словами из примеров. Сама на такие вопросы не отвечай. \
Общие вопросы, не об этих устройствах, — answer."""


def system(now: datetime | None = None) -> str:
    """Промпт с сегодняшней датой: без неё «в прошлую пятницу» не посчитать.
    Дата в конце — начало промпта остаётся в кэше локальной модели."""
    about = plugins.about()
    own = f"\n\n{_OWN}\n\n{about}" if about else ""
    return f"{SYSTEM}{own}\n\nСегодня {(now or CONFIG.now()):%Y-%m-%d}."


SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string",
                   "enum": ["alarm_set", "timer_set", "reminder_set", "weather", "clothes", "umbrella", "crypto", "fiat", "music_play",
                            "own", "answer", "none"]},
        "hour": {"type": ["integer", "null"]},
        "minute": {"type": ["integer", "null"]},
        "delay_seconds": {"type": ["integer", "null"]},
        "day": {"type": ["string", "null"]},
        "seconds": {"type": ["integer", "null"]},
        "city": {"type": ["string", "null"]},
        "when": {"type": ["string", "null"]},
        "coin": {"type": ["string", "null"]},
        "coin_name": {"type": ["string", "null"]},
        "currency": {"type": ["string", "null"]},
        "currency_from": {"type": ["string", "null"]},
        "amount": {"type": ["number", "null"]},
        "date": {"type": ["string", "null"]},
        "date_to": {"type": ["string", "null"]},
        "change": {"type": ["boolean", "null"]},
        "query": {"type": ["string", "null"]},
        "text": {"type": ["string", "null"]},
        "answer": {"type": ["string", "null"]},
    },
    "required": ["intent"],
}


class Llm:
    def __init__(self, url: str, model: str, timeout: float, keep_alive: str = "24h") -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.keep_alive = keep_alive

    def models(self) -> list[str]:
        """Модели, скачанные в Ollama."""
        try:
            r = httpx.get(f"{self.url}/api/tags", timeout=3)
            return sorted(m["name"] for m in r.json().get("models", []))
        except Exception:
            return []

    def switch(self, model: str) -> None:
        """Сменить модель: старую выгрузить из памяти (у MiniPC 14 ГБ, две
        модели вместе не помещаются), новую загрузить заранее, чтобы первый
        вопрос не ждал загрузки."""
        old, self.model = self.model, model
        try:
            if old != model:
                httpx.post(f"{self.url}/api/generate", json={"model": old, "keep_alive": 0}, timeout=30)
            httpx.post(f"{self.url}/api/generate", json={"model": model, "keep_alive": self.keep_alive},
                       timeout=120)
        except Exception as e:
            print(f"[LLM] смена модели: {e}", flush=True)

    def unload(self) -> None:
        """Локальную модель выключили — освободить память MiniPC."""
        try:
            httpx.post(f"{self.url}/api/generate", json={"model": self.model, "keep_alive": 0}, timeout=30)
            print(f"[LLM] {self.model} выгружена из памяти", flush=True)
        except Exception as e:
            print(f"[LLM] не удалось выгрузить {self.model}: {e}", flush=True)

    def warm(self, attempts: int = 30, pause: float = 10.0, wanted=lambda: True) -> bool:
        """Загрузить модель в память при запуске сервера, чтобы первый вопрос
        после перезагрузки MiniPC не ждал её загрузки с диска. Ollama после
        перезагрузки может подняться позже контейнера — поэтому повторы
        (по умолчанию до 5 минут). Запрос без prompt только загружает модель.
        wanted() — False, если модель успели выключить на странице настроек."""
        for i in range(attempts):
            if not wanted():
                return False
            t0 = time.time()
            try:
                r = httpx.post(f"{self.url}/api/generate", json={"model": self.model, "keep_alive": self.keep_alive},
                               timeout=300)
                r.raise_for_status()
                print(f"[LLM] {self.model} загружена в память за {time.time() - t0:.0f} с", flush=True)
                if not wanted():  # выключили, пока загружалась
                    self.unload()
                    return False
                return True
            except Exception as e:
                if i + 1 < attempts:
                    time.sleep(pause)
                else:
                    print(f"[LLM] не удалось загрузить {self.model} заранее: {e}", flush=True)
        return False

    def available(self) -> bool:
        try:
            r = httpx.get(f"{self.url}/api/tags", timeout=3)
            names = [m["name"] for m in r.json().get("models", [])]
            return any(n == self.model or n.split(":")[0] == self.model for n in names)
        except Exception:
            return False

    def ask(self, text: str, history: list[dict] | None = None) -> dict | None:
        try:
            r = httpx.post(f"{self.url}/api/chat", timeout=self.timeout, json={
                "model": self.model,
                "stream": False,
                "format": SCHEMA,
                # Без «рассуждений» (gemma4, qwen3.5 и др.): они добавляют
                # десятки секунд до ответа. Старые модели поле игнорируют.
                "think": False,
                # Модель остаётся в памяти: иначе первый запрос после паузы
                # ждёт её загрузки с диска
                "keep_alive": self.keep_alive,
                # Контекст 4096 токенов: промпт и ответ занимают меньше тысячи,
                # а по умолчанию Ollama берёт 32768 — лишние гигабайты памяти
                "options": {"temperature": 0, "num_ctx": 4096},
                "messages": [{"role": "system", "content": system()}, *(history or []),
                             {"role": "user", "content": text}],
            })
            r.raise_for_status()
            return json.loads(r.json()["message"]["content"])
        except Exception as e:
            print(f"[LLM] ошибка: {e}", flush=True)
            return None

    def parse(self, text: str, now: datetime, history: list[dict] | None = None) -> Parsed | None:
        j = self.ask(text, history)
        return to_parsed(j, now) if j else None


def _int(v, lo: int, hi: int) -> int | None:
    return v if isinstance(v, int) and lo <= v <= hi else None


def to_parsed(j: dict, now: datetime) -> Parsed:
    """Проверка ответа LLM и расчёт дат кодом. Непригодный ответ → none."""
    from .replies import relative_day
    intent = j.get("intent")
    if intent in ("alarm_set", "reminder_set"):
        delay = _int(j.get("delay_seconds"), 1, 7 * 86400)
        if delay:
            h, m, day = relative_day(now, delay)
        else:
            h, m = _int(j.get("hour"), 0, 23), _int(j.get("minute") or 0, 0, 59)
            if h is None or m is None:
                return Parsed("none", {"reason": f"{intent}_no_time"})
            day = j.get("day") if j.get("day") in ("today", "tomorrow", "after_tomorrow") else \
                day_for(h, m, [], now)
        slots = {"hour": h, "minute": m, "day": day}
        if intent == "reminder_set":
            slots["text"] = (j.get("text") or "").strip()
        return Parsed(intent, slots)
    if intent == "timer_set":
        s = _int(j.get("seconds"), 1, 24 * 3600)
        return Parsed("timer_set", {"seconds": s}) if s else Parsed("none", {"reason": "timer_no_duration"})
    if intent in ("weather", "clothes", "umbrella"):
        when = j.get("when") if j.get("when") in ("now", "today", "tomorrow", "after_tomorrow") else "today"
        slots = {"when": when, "city": (j.get("city") or None)}
        if intent != "weather":  # совет по погоде (wear.py)
            slots["wear"] = intent
        return Parsed("weather", slots)
    when = dates.valid(j.get("date"))
    to = dates.valid(j.get("date_to"))
    past = {"date": when} if when else {}
    if j.get("change") is True:
        past = rates.change(when or (now.date() - timedelta(days=1)).isoformat(), to, now.date())
    elif when and to and to != when:
        past["date_to"] = to
    if intent == "crypto" and (j.get("coin") or "").strip():
        known = crypto.known(j["coin"])  # как у правил — чтобы «а год назад?» нашло ту же монету
        which = {"coins": [known]} if known else {"coin": j["coin"].strip(), "name": j.get("coin_name") or ""}
        return Parsed("crypto", {**which, "currency": (j.get("currency") or "usd").lower(), **past})
    if intent == "fiat" and (j.get("currency_from") or "").strip():
        amount = j.get("amount")
        ok = isinstance(amount, (int, float)) and 0 < amount < 1e12 and amount != 1
        return Parsed("fiat", {"from": [j["currency_from"].strip().lower()],
                               "to": (j.get("currency") or "").strip().lower() or None,
                               "amount": round(amount, 1) or None if ok else None, **past})
    if intent == "music_play":
        return Parsed("music_play", {"query": j.get("query") or ""})
    if intent == "own" and (j.get("query") or "").strip():
        return Parsed("own", {"query": j["query"].strip()})  # ответит дополнение: app.understand
    if intent == "answer" and (j.get("answer") or "").strip():
        return Parsed("answer", {"answer": j["answer"].strip()})
    return Parsed("none")
