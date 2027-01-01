"""HTTP API сервера SFERA (протокол: docs/PROTOCOL.md).

  uvicorn sfera_server.app:app --host 0.0.0.0 --port 8765
"""

import asyncio
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.parse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect

from . import __version__, clarify, mulaw, noise, plugins, radio, replies, rules, runtime, second, telegram, weather
from .config import CONFIG
from .dialog import Dialog
from .rules import Parsed

RATE = 16000
MAX_UTTERANCE_S = 15

class JsonLine(JSONResponse):
    """JSON с переводом строки в конце: в терминале (curl) приглашение не
    прилипает к ответу. Плате и клиентам JSON это не мешает."""

    def render(self, content) -> bytes:
        return super().render(content) + b"\n"


app = FastAPI(title="SFERA server", version=__version__, default_response_class=JsonLine)


KEY_HEADER = "X-Sfera-Key"


def _authorized(request: Request) -> bool:
    return not CONFIG.key or hmac.compare_digest(request.headers.get(KEY_HEADER, ""), CONFIG.key)


@app.middleware("http")
async def _check_key(request: Request, call_next):
    """Без верного ключа — 401. /v1/health отвечает всегда (проверка Docker),
    но без ключа только ok и версией."""
    # /settings — статическая страница без данных: ключ она спросит сама
    if request.url.path not in ("/v1/health", "/settings") and not _authorized(request):
        return JsonLine({"detail": "нужен ключ доступа (заголовок X-Sfera-Key)"}, status_code=401)
    return await call_next(request)


@app.exception_handler(HTTPException)
async def _http_error(_request: Request, exc: HTTPException) -> JsonLine:
    return JsonLine({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

_models: dict = {}
# Память разговора для LLM (последние пары «вопрос — ответ»)
DIALOG = Dialog(CONFIG.dialog_ttl, CONFIG.dialog_turns)
_audio: dict[str, tuple[float, bytes]] = {}
_audio_lock = threading.Lock()


@app.on_event("startup")
def _load() -> None:
    from .cloud import Gemini
    from .llm import Llm
    from .stt import Stt
    from .tts import Tts
    t0 = time.time()
    runtime.load()
    _models["tts"] = Tts(CONFIG.models_dir, CONFIG.tts_speaker)
    _models["stt"] = Stt(CONFIG.models_dir, CONFIG.stt_model, CONFIG.stt_compute, CONFIG.stt_threads,
                         CONFIG.stt_beam, CONFIG.stt_prompt)
    _models["llm"] = Llm(CONFIG.llm_url, CONFIG.llm_model, CONFIG.llm_timeout, CONFIG.llm_keep_alive)
    _models["cloud"] = Gemini(CONFIG.gemini_key, CONFIG.cloud_timeout) if CONFIG.gemini_key else None
    llm = _local_llm()
    print(f"[SFERA] версия {__version__}, модели загружены за {time.time() - t0:.0f} с: STT {CONFIG.stt_model}, TTS "
          f"{CONFIG.tts_speaker}, LLM {CONFIG.llm_model if llm else 'выключена'}"
          f"{'' if not llm or llm.available() else ' (недоступна: ' + CONFIG.llm_url + ')'}"
          f"{', облако ' + CONFIG.cloud_model if _cloud_llm() else ''}", flush=True)
    plugins.load(CONFIG.plugins_dir)
    BOT.configure(CONFIG.tg_token, CONFIG.tg_admin)
    plugins.start(BOT.send)
    if llm:
        # Модель — в память сразу, в фоне: сервер отвечает на команды по
        # правилам, не дожидаясь её загрузки
        _warm_llm()


def _local_llm():
    """Локальная модель (Ollama) или None, если её выключили на странице настроек."""
    return _models.get("llm") if CONFIG.llm_enabled else None


def _cloud_llm():
    """Облачная модель (Gemini) или None: нет ключа, не выбрана или выключена."""
    return _models.get("cloud") if CONFIG.cloud_enabled and CONFIG.cloud_model else None


def _warm_llm() -> None:
    threading.Thread(target=_models["llm"].warm, kwargs={"wanted": lambda: CONFIG.llm_enabled}, name="llm-warm",
                     daemon=True).start()


def _store_audio(pcm: bytes) -> str | None:
    if not pcm:
        return None
    aid = hashlib.sha1(pcm).hexdigest()[:16]
    now = time.time()
    with _audio_lock:
        for k in [k for k, (ts, _) in _audio.items() if now - ts > CONFIG.audio_ttl_s]:
            del _audio[k]
        _audio[aid] = (now, pcm)
    return f"/v1/audio/{aid}.pcm"


INLINE_HEADER = "X-Sfera-Inline"


def _inline(request: Request) -> bool:
    """Клиент просит голос в том же ответе (колонка): без второго запроса за
    /v1/audio — через интернет это лишнее TLS-рукопожатие."""
    return request.headers.get(INLINE_HEADER) == "1"


# Голос в µ-law (8 бит вместо 16): колонка просит его через интернет, где
# скорость TCP у ESP32 упирается в ~33 КБ/с. Фразу в µ-law она шлёт с
# Content-Type audio/basic — после того как увидела этот заголовок в ответе.
AUDIO_HEADER = "X-Sfera-Accept-Audio"
MULAW_TYPE = "audio/basic"


def _audio_format(request: Request) -> str:
    return "mulaw" if _inline(request) and request.headers.get(AUDIO_HEADER) == "mulaw" else "pcm"


def _respond(parsed: Parsed, text: str, timing: dict, inline: bool = False, fmt: str = "pcm") -> dict | Response:
    """Ответ JSON (docs/PROTOCOL.md). С inline — одним телом: строка JSON,
    перевод строки и сразу голос (PCM или µ-law — fmt, заголовок X-Sfera-Audio);
    длина JSON со \n — в X-Sfera-Json-Length."""
    now = CONFIG.now()
    t0 = time.time()
    question = clarify.missing(parsed)
    try:
        reply = replies.build(parsed, now, CONFIG.city)
    except Exception as e:  # сеть до Open-Meteo, CoinGecko, ЦБ и т. п.
        print(f"[SFERA] ошибка ответа: {e}", flush=True)
        reply = "Не получилось узнать. Попробуйте позже." if parsed.intent in ("weather", "crypto", "fiat") else None
    timing["reply"] = int((time.time() - t0) * 1000)
    t0 = time.time()
    pcm = _models["tts"].synth(reply) if reply else b""
    timing["tts"] = int((time.time() - t0) * 1000)
    out = {
        "text": text,
        # Напоминание без текста плата поставить не должна: сначала спросим, о чём
        "intent": "none" if question else parsed.intent,
        "slots": {k: v for k, v in parsed.slots.items() if k not in ("reason", "answer", "say")},
        "reply": reply,
        "audio": None if inline else _store_audio(pcm),
        "audio_ms": len(pcm) // 2 * 1000 // RATE,
        "timing_ms": timing,
        # Часовой пояс для часов платы (POSIX TZ): колонка берёт его сама
        "tz": runtime.posix_tz(CONFIG.tz),
    }
    print(f"[SFERA] «{text}» → {parsed.intent} {out['slots']} «{reply}» {timing}", flush=True)
    remember(text, parsed, reply)
    # Колонка ждёт ответа на свой вопрос: плата отдаст следующую фразу серверу,
    # даже если модель узнала в ней команду («Отмена» — «Отмени таймер»)
    out["ask"] = DIALOG.pending() is not None
    if not inline:
        return out
    audio = mulaw.encode(pcm) if fmt == "mulaw" else pcm
    out["audio_bytes"] = len(audio)
    head = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    return Response(head + audio, media_type="application/octet-stream",
                    headers={"X-Sfera-Json-Length": str(len(head)), "X-Sfera-Audio": fmt})


def remember(text: str, parsed: Parsed, reply: str | None) -> None:
    """Память разговора: фразы пользователя и ответы — для следующего вопроса
    к LLM. Прощание и непонятое («не поняла») не запоминаются."""
    if not text.strip():  # фраза самой платы (/v1/say, /v1/intent)
        return
    question = clarify.missing(parsed)
    if question:
        DIALOG.ask(question, reply or "")
        return
    if parsed.intent == "repeat":
        DIALOG.touch()
        return
    if parsed.intent != "none":  # непонятое — колонка всё ещё ждёт ответа
        DIALOG.ask(None)
    if parsed.intent not in ("none", "bye"):
        DIALOG.add(text.strip(), parsed.intent, reply, slots=parsed.slots)


_llm_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="llm")


def ask_llm(text: str, timing: dict) -> Parsed | None:
    """Сначала облачная модель (если включена). Молчит дольше cloud_hedge
    (бесплатный Gemini иногда зависает на 10+ с) или ответила ошибкой —
    спрашивается и локальная, ответ берётся от первой ответившей; опоздавшая
    доработает в фоне впустую. timing["llm"] — всё время LLM (его показывает
    колонка), llm_cloud — время облака, если оно успело ответить."""
    from .llm import to_parsed
    cloud, llm = _cloud_llm(), _local_llm()
    history = DIALOG.history()
    now = CONFIG.now()
    t0 = time.time()
    if not cloud:
        if not llm:
            return None
        parsed = llm.parse(text, now, history)
        timing["llm"] = int((time.time() - t0) * 1000)
        return parsed

    fc = _llm_pool.submit(cloud.ask, CONFIG.cloud_model, text, history)
    fl = None
    pending = {fc}
    done, _ = wait(pending, timeout=CONFIG.cloud_hedge)
    if not done and llm:
        print(f"[SFERA] облако молчит {CONFIG.cloud_hedge:g} с — спрашиваю и локальную модель", flush=True)
        fl = _llm_pool.submit(llm.parse, text, now, history)
        pending.add(fl)
    parsed = None
    while pending and parsed is None:
        done, pending = wait(pending, return_when=FIRST_COMPLETED)
        for f in done:
            if f is fc:
                timing["llm_cloud"] = int((time.time() - t0) * 1000)
                j = f.result()
                if j:
                    parsed = to_parsed(j, now)
                    break
                if fl is None and llm:  # облако ответило ошибкой — сразу локальная
                    fl = _llm_pool.submit(llm.parse, text, now, history)
                    pending.add(fl)
            elif f.result() is not None:
                parsed = f.result()
                break
    timing["llm"] = int((time.time() - t0) * 1000)
    return parsed


_second_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="second")


def _listen_again(text: str, pcm: bytes, timing: dict) -> Parsed | None:
    """Правила не поняли короткую фразу: распознать ещё раз с другой подсказкой."""
    t0 = time.time()
    try:
        stt = _models["stt"]
        again = stt.transcribe(pcm, f"{stt.prompt} {second.HINT}")
    except Exception as e:
        print(f"[SFERA] второе прослушивание: {e}", flush=True)
        return None
    parsed = second.command(text, again, CONFIG.now())
    timing["stt2"] = int((time.time() - t0) * 1000)
    print(f"[SFERA] второе прослушивание: «{text}» → «{again}»: {parsed.intent if parsed else 'не команда'}", flush=True)
    return parsed


def ask_or_listen(text: str, pcm: bytes | None, timing: dict) -> Parsed | None:
    """LLM, а для короткой фразы — ещё и второе прослушивание. Идут разом, чтобы
    обычный вопрос не ждал; нашлась команда — ответ LLM не нужен."""
    if not pcm or not second.worth(text, len(pcm) / 2 / RATE):
        return ask_llm(text, timing)
    t_llm: dict = {}
    llm = _second_pool.submit(ask_llm, text, t_llm)
    parsed = _listen_again(text, pcm, timing)
    if parsed:
        llm.add_done_callback(lambda f: f.exception())  # ответ никто не ждёт
        return parsed
    parsed = llm.result()
    timing.update(t_llm)
    return parsed


def understand(text: str, pcm: bytes | None = None) -> tuple[Parsed, dict]:
    """Текст → намерение: сначала правила, потом LLM. pcm — звук фразы, чтобы
    послушать её ещё раз (нет — фраза пришла текстом)."""
    timing = {}
    t0 = time.time()
    if not text.strip():
        return Parsed("none", {"reason": "empty"}), timing
    # Выдумки Whisper на музыке («ПОЗИТИВНАЯ МУЗЫКА», «Продолжение следует…»)
    # Одни цифры («19:30») — тоже шум, если колонка не спрашивала время
    pending = DIALOG.pending()
    clean, dropped = noise.strip(text)
    if dropped and not (pending and not clean and any(c.isdigit() for c in text)):
        if not clean:
            return Parsed("none", {"reason": "noise"}), timing
        text = clean
    # Ответ на вопрос колонки: «Когда напомнить?» — «через пять минут»
    parsed = clarify.answer(pending, text, CONFIG.now()) if pending else None
    if parsed:
        timing["rules"] = int((time.time() - t0) * 1000)
        return parsed, timing
    own = plugins.answer(text, CONFIG.now())
    if own:
        timing["plugin"] = int((time.time() - t0) * 1000)
        return Parsed("answer", {"answer": own}), timing
    parsed = rules.parse(text, CONFIG.now(), DIALOG.quotes(), DIALOG.aside)
    ack = parsed is not None and parsed.slots.get("reason") == "ack"
    if ack and not pending and DIALOG.last_reply().rstrip().endswith("?"):
        ack, parsed = False, None  # «Рассказать ещё?» — «Хорошо»: это ответ для LLM
    if parsed and parsed.intent == "repeat":
        parsed.slots["answer"] = DIALOG.last_reply()
    timing["rules"] = int((time.time() - t0) * 1000)
    # «Поставь будильник» — спросить время можно и без LLM
    short = parsed is not None and clarify.missing(parsed) is not None and len(text.split()) <= 3
    if (parsed is None or parsed.intent == "none") and not short and not ack:
        # Ждём ответ на свой вопрос — команду вместо него не ищем
        from_llm = ask_or_listen(text, None if pending else pcm, timing)
        if from_llm and from_llm.intent == "own":  # вопрос дополнению, исправленный от ослышек
            own = plugins.answer(from_llm.slots["query"], CONFIG.now())
            print(f"[SFERA] нейросеть: это «{from_llm.slots['query']}»", flush=True)
            from_llm = Parsed("answer", {"answer": own}) if own else Parsed("none")
        # переспрос правил («на какое время?») точнее, чем «не поняла» от LLM
        if from_llm and (from_llm.intent != "none" or parsed is None):
            parsed = from_llm
    parsed = parsed or Parsed("none")
    if pending:
        parsed = clarify.adopt(pending, parsed, text, CONFIG.now())
    if parsed.intent in ("radio_play", "radio_next"):
        t0 = time.time()
        pick_station(parsed)
        timing["radio"] = int((time.time() - t0) * 1000)
    if parsed.intent == "radio_stop":
        radio.stopped()
    return parsed, timing


def pick_station(parsed: Parsed) -> None:
    """Станция для radio_play / radio_next: слоты name, say и stream — путь
    потока для колонки. Не нашлась — слотов нет, колонка ничего не включает."""
    st = radio.choose(parsed.intent, parsed.slots.get("query", ""), parsed.slots.get("text", ""))
    parsed.slots.pop("text", None)
    if not st:
        return
    radio.remember(st)
    runtime.save()
    parsed.slots.update({"station": st["id"], "name": st["name"], "say": radio.say_name(st),
                         "stream": "/v1/radio/stream?id=" + urllib.parse.quote(st["id"])})


# Метка «фраза закончилась» в конце звука (запрос с X-Sfera-End-Mark: 1). Плата
# ещё ~0,8 с решает, нужен ли ей сервер, а звук уже весь здесь: распознаём сразу.
# Та же строка — kEndMark в src/server_link.cpp
END_MARK = b"SFERA-PHRASE-END"


async def _read_utterance(request: Request, is_mulaw: bool, on_end=None) -> bytes | None:
    """Тело фразы. Колонка шлёт его по кускам (chunked), пока человек говорит
    (docs/PROTOCOL.md) — читаем по мере прихода, лишнее отсекаем сразу.
    on_end(тело) — пришла метка конца фразы, но запрос ещё открыт.
    None — колонка оборвала запрос: команду выполнила сама или ложное начало."""
    marked = request.headers.get("x-sfera-end-mark") == "1"
    limit = MAX_UTTERANCE_S * RATE * (1 if is_mulaw else 2) + (len(END_MARK) if marked else 0)
    body = bytearray()
    try:
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                raise HTTPException(413, f"не длиннее {MAX_UTTERANCE_S} с")
            if marked and chunk and on_end and body.endswith(END_MARK):
                on_end(bytes(body[:-len(END_MARK)]))
    except ClientDisconnect:
        return None
    if marked and body.endswith(END_MARK):
        del body[-len(END_MARK):]
    return bytes(body)


def _transcribe(pcm: bytes) -> tuple[str, int]:
    """Текст и сколько мс ушло на распознавание."""
    t0 = time.time()
    # Колонка спросила время — подсказать Whisper, какие бывают ответы: без этого
    # короткое «Через две минуты» он слышит как «Тбилис две минуты»
    hint = clarify.hint(DIALOG.pending())
    text = _models["stt"].transcribe(pcm, hint) if hint else _models["stt"].transcribe(pcm)
    return text, int((time.time() - t0) * 1000)


@app.post("/v1/utterance")
async def utterance(request: Request):
    is_mulaw = request.headers.get("content-type", "").split(";")[0].strip() == MULAW_TYPE
    from starlette.concurrency import run_in_threadpool
    early: tuple[bytes, asyncio.Future] | None = None

    def on_end(body: bytes) -> None:
        """Распознать заранее. Только распознать: отвечать и запоминать фразу
        можно, лишь когда плата решит, что она для сервера (конец запроса)."""
        nonlocal early
        pcm = mulaw.decode(body) if is_mulaw else body
        if len(pcm) < RATE // 5 or len(pcm) % 2:
            return
        task = asyncio.ensure_future(run_in_threadpool(_transcribe, pcm))
        # Плата оборвала запрос — результат никто не ждёт, и ошибка не нужна
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        early = (body, task)

    pcm = await _read_utterance(request, is_mulaw, on_end)
    if pcm is None:
        return Response(status_code=499)  # отвечать некому
    ready = early[1] if early and early[0] == pcm else None  # распознаём ровно эту фразу
    if is_mulaw:
        pcm = mulaw.decode(pcm)
    if len(pcm) < RATE // 5 or len(pcm) % 2:
        raise HTTPException(400, "нужен PCM 16 кГц 16 бит моно")
    inline, fmt = _inline(request), _audio_format(request)
    t0 = time.time()
    text, stt_ms = await (ready if ready else run_in_threadpool(_transcribe, pcm))
    # stt — сколько распознавания ждали; остальное прошло, пока плата решала
    stt = {"stt": stt_ms}
    if ready:
        waited = int((time.time() - t0) * 1000)
        stt = {"stt": waited, "stt_early": max(0, stt_ms - waited)}

    def work() -> dict:
        parsed, timing = understand(text, pcm)
        return _respond(parsed, text, {**stt, **timing}, inline, fmt)
    return await run_in_threadpool(work)


@app.post("/v1/text")
def text_endpoint(request: Request, body: dict = Body(...)):
    """Отладка без звука: {"text": "поставь будильник на семь"}."""
    text = str(body.get("text", ""))
    parsed, timing = understand(text)
    return _respond(parsed, text, timing, _inline(request), _audio_format(request))


@app.post("/v1/intent")
def intent(request: Request, body: dict = Body(...)):
    name = body.get("intent")
    inline = (_inline(request), _audio_format(request))
    if name == "weather":
        when = body.get("when") if body.get("when") in ("now", "today", "tomorrow", "after_tomorrow") else "today"
        return _respond(Parsed("weather", {"when": when, "city": body.get("city")}), "", {}, *inline)
    if name in ("time", "date"):
        return _respond(Parsed(name), "", {}, *inline)
    if name == "timer_left":
        return _respond(Parsed("timer_left", {"seconds": int(body.get("seconds") or 0)}), "", {}, *inline)
    if name == "alarm_list":
        alarms = [{"hour": int(a["hour"]) % 24, "minute": int(a["minute"]) % 60, "day": a.get("day")}
                  for a in body.get("alarms") or [] if isinstance(a, dict) and "hour" in a and "minute" in a]
        return _respond(Parsed("alarm_list", {"alarms": alarms}), "", {}, *inline)
    if name in ("left", "reminder_left"):
        slots = {k: max(0, int(body[k])) for k in ("timer", "reminder", "alarm")
                 if isinstance(body.get(k), (int, float)) and not isinstance(body.get(k), bool)}
        return _respond(Parsed(name, {**slots, "text": str(body.get("text") or ""), "board": True}), "", {}, *inline)
    if name == "reminder_list":
        items = [{"hour": int(a["hour"]) % 24, "minute": int(a["minute"]) % 60, "day": a.get("day"),
                  "text": str(a.get("text") or "")}
                 for a in body.get("reminders") or [] if isinstance(a, dict) and "hour" in a and "minute" in a]
        total = max(len(items), int(body.get("total") or 0))
        return _respond(Parsed(name, {"items": items, "total": total}), "", {}, *inline)
    raise HTTPException(400, f"неизвестное намерение {name!r}")


@app.post("/v1/say")
def say(request: Request, body: dict = Body(...)):
    text = str(body.get("text", "")).strip()
    if not text:
        raise HTTPException(400, "пустой текст")
    return _respond(Parsed("answer", {"answer": text}), "", {}, _inline(request), _audio_format(request))


@app.post("/v1/dialog/end")
def dialog_end() -> dict:
    """«Отбой», который узнала сама плата (фраза до сервера не дошла). Память
    разговора не стирается: она забудется сама после паузы."""
    DIALOG.ask(None)  # «Стоп» вместо ответа на вопрос: больше не ждём
    print("[SFERA] конец разговора на колонке", flush=True)
    return {"ok": True}


@app.post("/v1/board")
def board(body: dict = Body(...)) -> dict:
    """Колонка раз в 30 с сообщает о себе (версия, IP, «только что включилась»,
    отчёт об обновлении) и забирает команду из бота Telegram (docs/PROTOCOL.md)."""
    ans = BOT.board_poll(body)
    if geo := weather.home(CONFIG.city):
        ans["geo"] = geo  # погода без сервера
    return ans


@app.get("/v1/aec")
def aec_state() -> dict:
    """Подавление эха на колонке — для страницы настроек (она спрашивает
    раз в 2 с; пока спрашивает, колонка опрашивает сервер чаще)."""
    return BOT.aec_view()


@app.post("/v1/aec")
def aec_command(body: dict = Body(...)) -> dict:
    """{"action": "cal"|"on"|"off"|"delay", "delay_ms"?} — колонка заберёт
    команду при следующем опросе /v1/board."""
    delay = body.get("delay_ms")
    if delay is not None and (isinstance(delay, bool) or not isinstance(delay, (int, float))):
        raise HTTPException(400, "задержка — число миллисекунд")
    try:
        BOT.aec_command(str(body.get("action") or ""), None if delay is None else int(delay))
    except LookupError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/v1/audio/{aid}.pcm")
def audio(aid: str) -> Response:
    with _audio_lock:
        hit = _audio.get(aid)
    if not hit:
        raise HTTPException(404, "нет такого ответа (истёк срок хранения)")
    return Response(hit[1], media_type="application/octet-stream")


# --- Радио -----------------------------------------------------------------------
@app.get("/v1/radio/stream")
def radio_stream(request: Request, id: str) -> StreamingResponse:
    """Поток станции для колонки: µ-law 16 кГц моно без конца (docs/PROTOCOL.md).
    Колонка просит его по HTTP/1.0 — тело идёт без chunked, до закрытия."""
    st = radio.lookup(id) or {"id": id, "name": id}
    if not radio.resolve(st) and not st.get("url"):
        raise HTTPException(404, "нет такой станции")
    # Станция открывается до ответа: не открылась — 502, колонка скажет «станция
    # не отвечает» и не будет переподключаться к пустому потоку
    try:
        container, url = radio.open_station(st)
    except radio.StationDown as e:
        print(f"[RADIO] «{st['name']}» не отвечает: {e}", flush=True)
        raise HTTPException(502, f"станция «{st['name']}» не отвечает")
    print(f"[RADIO] колонка {request.client.host if request.client else '?'} слушает «{st['name']}»", flush=True)
    client = request.client.host if request.client else ""
    return StreamingResponse(radio.stream(url, client, container=container), media_type="audio/basic",
                             headers={"X-Sfera-Audio": "mulaw", "Cache-Control": "no-store"})


@app.get("/v1/radio/stations")
def radio_stations() -> dict:
    return {"stations": [{"id": s["id"], "name": s["name"]} for s in radio.STATIONS], "last": radio.LAST}


@app.post("/v1/radio/stations")
def set_radio_stations(body: dict = Body(...)) -> dict:
    """Весь список станций со страницы настроек (порядок — для «следующая станция»)."""
    items = body.get("stations")
    if not isinstance(items, list) or len(items) > 50:
        raise HTTPException(400, "нужен список stations (до 50 станций)")
    clean = [s for s in (radio.sanitize(x) for x in items) if s]
    if len(clean) != len(items):
        raise HTTPException(400, "у каждой станции нужны id и название")
    radio.STATIONS = clean
    runtime.save()
    print(f"[SFERA] станции радио: {', '.join(s['name'] for s in clean) or 'нет'}", flush=True)
    return radio_stations()


@app.get("/v1/radio/search")
def radio_search(q: str) -> dict:
    if not q.strip():
        raise HTTPException(400, "пустой запрос")
    try:
        return {"results": radio.search(q.strip(), 10)}
    except RuntimeError as e:
        raise HTTPException(502, str(e))


# --- Настройки на лету (страница /settings) ------------------------------------
_stt_loading = threading.Event()


@app.get("/settings")
def settings_page() -> Response:
    import os
    with open(os.path.join(os.path.dirname(__file__), "settings.html"), encoding="utf-8") as f:
        return Response(f.read(), media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


def _settings_view() -> tuple[dict, dict]:
    llm, cloud = _models.get("llm"), _models.get("cloud")
    options = {"tts_speaker": runtime.SPEAKERS, "stt_model": runtime.STT_MODELS,
               "llm_model": llm.models() if llm else [], "cloud_model": cloud.models() if cloud else [],
               "tz": runtime.TZ_SUGGESTIONS}
    return {**runtime.current(), "cloud_enabled": bool(_cloud_llm())}, options


@app.get("/v1/settings")
def get_settings() -> dict:
    values, options = _settings_view()
    return {
        "version": __version__,
        "values": values,
        "options": options,
        # Без ключа в .env список облачных моделей пуст: страница подскажет
        "cloud_key": bool(_models.get("cloud")),
        "stt_loading": _stt_loading.is_set(),
        # Токен бота наружу не отдаётся: только задан он или нет
        "telegram": {"token_set": bool(CONFIG.tg_token), "admin": CONFIG.tg_admin},
    }


def _reload_stt(name: str) -> None:
    from .stt import Stt
    t0 = time.time()
    try:
        _models["stt"] = Stt(CONFIG.models_dir, name, CONFIG.stt_compute, CONFIG.stt_threads, CONFIG.stt_beam,
                             CONFIG.stt_prompt)
        print(f"[SFERA] распознавание речи: {name}, загружено за {time.time() - t0:.0f} с", flush=True)
    except Exception as e:
        print(f"[SFERA] не удалось загрузить Whisper {name}: {e}", flush=True)
    finally:
        _stt_loading.clear()


SETTING_NAMES = {"city": "город", "tz": "часовой пояс", "tts_speaker": "голос", "llm_model": "модель LLM",
                 "cloud_model": "облачная модель", "stt_model": "распознавание речи",
                 "llm_enabled": "локальная модель", "cloud_enabled": "облачная модель"}


def _unload_llm() -> None:
    llm = _models["llm"]
    llm.unload()
    llm.model = CONFIG.llm_model


def apply_settings(new: dict) -> list[str]:
    """Проверить и применить настройки (страница и бот Telegram). Возвращает
    названия изменённых; ValueError — что не так."""
    flags = {k: new[k] for k in runtime.FLAGS if new.get(k) is not None}
    if not all(isinstance(v, bool) for v in flags.values()):
        raise ValueError("включение модели — true или false")
    new = {k: str(v).strip() for k, v in new.items() if k in runtime.EDITABLE and v is not None} | flags
    if new.get("cloud_model") == "":  # «не использовать» — это выключить, а выбор помнить
        del new["cloud_model"]
        new["cloud_enabled"] = False
    llm, cloud = _models.get("llm"), _models.get("cloud")
    if "city" in new and not new["city"]:
        raise ValueError("пустой город")
    if "tz" in new and not runtime.valid_tz(new["tz"]):
        raise ValueError(f"неизвестный часовой пояс «{new['tz']}» (пример: Europe/Moscow)")
    if "tts_speaker" in new and new["tts_speaker"] not in runtime.SPEAKERS:
        raise ValueError(f"нет голоса «{new['tts_speaker']}»")
    if "stt_model" in new and new["stt_model"] not in runtime.STT_MODELS:
        raise ValueError(f"нет модели распознавания «{new['stt_model']}»")
    if "llm_model" in new and new["llm_model"] != CONFIG.llm_model and (not llm or new["llm_model"] not in llm.models()):
        raise ValueError(f"модель «{new['llm_model']}» не скачана в Ollama (ollama pull …)")
    name = new.get("cloud_model", CONFIG.cloud_model)
    if name != CONFIG.cloud_model or (new.get("cloud_enabled") and not _cloud_llm()):
        if not cloud:
            raise ValueError("нет ключа Gemini: задайте SFERA_GEMINI_KEY в server/.env")
        if not name:
            raise ValueError("облачная модель не выбрана")
        if name not in cloud.models():
            raise ValueError(f"нет облачной модели «{name}»")
        # Google показывает в списке и модели, недоступные по этому ключу:
        # без проверки сервер молча отвечал бы локальной моделью
        err = cloud.check(name)
        if err:
            raise ValueError(f"модель «{name}» не отвечает — {err}")

    now = {**runtime.current(), "cloud_enabled": bool(_cloud_llm())}
    changed = [k for k, v in new.items() if v != now[k]]
    for k in changed:
        setattr(CONFIG, k, new[k])
    if "tts_speaker" in changed:
        _models["tts"].speaker = CONFIG.tts_speaker
    if llm and "llm_enabled" in changed:
        if CONFIG.llm_enabled:
            llm.model = CONFIG.llm_model
            _warm_llm()
        else:  # выгрузить ту, что в памяти, а новую (если выбрана) — запомнить
            threading.Thread(target=_unload_llm, daemon=True).start()
    elif llm and "llm_model" in changed:
        if CONFIG.llm_enabled:
            threading.Thread(target=llm.switch, args=(CONFIG.llm_model,), daemon=True).start()
        else:
            llm.model = CONFIG.llm_model
    if "stt_model" in changed:
        _stt_loading.set()
        threading.Thread(target=_reload_stt, args=(CONFIG.stt_model,), daemon=True).start()
    if changed:
        runtime.save()
        print(f"[SFERA] настройки изменены: {', '.join(f'{k}={getattr(CONFIG, k)}' for k in changed)}", flush=True)
    return list(dict.fromkeys(SETTING_NAMES[k] for k in changed))


def _telegram_values(body: dict) -> tuple[str, int]:
    """Токен бота и ID администратора из запроса страницы (проверка без
    применения). Только со страницы, с ключом сервера: из бота их не поменять."""
    token, admin = CONFIG.tg_token, CONFIG.tg_admin
    if body.get("tg_token_clear"):
        token = ""
    elif str(body.get("tg_token") or "").strip():
        token = str(body["tg_token"]).strip()
        if not re.fullmatch(r"\d{5,}:[\w-]{30,}", token):
            raise ValueError("токен бота не похож на выданный @BotFather (вид: 123456789:AA…)")
    if body.get("tg_admin") is not None:
        raw = str(body["tg_admin"]).strip()
        if raw and not raw.isdigit():
            raise ValueError("ID администратора — число (его пришлёт бот на любое сообщение)")
        admin = int(raw or 0)
    return token, admin


def _apply_telegram(token: str, admin: int) -> list[str]:
    changed = []
    if token != CONFIG.tg_token:
        changed.append("токен бота" if token else "бот выключен")
    if admin != CONFIG.tg_admin:
        changed.append("администратор")
    if changed:
        CONFIG.tg_token, CONFIG.tg_admin = token, admin
        runtime.save()
        BOT.configure(token, admin)
        print(f"[SFERA] Telegram: {', '.join(changed)}", flush=True)
    return changed


@app.post("/v1/settings")
def set_settings(body: dict = Body(...)) -> dict:
    """Частичное обновление: city, tz, tts_speaker, llm_enabled, llm_model,
    cloud_enabled, cloud_model, stt_model,
    tg_token (tg_token_clear), tg_admin."""
    try:
        token, admin = _telegram_values(body)
        changed = apply_settings(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    changed += _apply_telegram(token, admin)
    return {"changed": changed, "values": runtime.current(),
            "telegram": {"token_set": bool(CONFIG.tg_token), "admin": CONFIG.tg_admin}}


BOT = telegram.Bot(_settings_view, apply_settings)


@app.post("/v1/settings/preview")
def preview_voice(body: dict = Body(...)) -> Response:
    """Пример голоса для страницы настроек — WAV, чтобы браузер проиграл сам."""
    import io
    import wave
    speaker = str(body.get("speaker") or CONFIG.tts_speaker)
    if speaker not in runtime.SPEAKERS:
        raise HTTPException(400, f"нет голоса «{speaker}»")
    text = str(body.get("text") or f"Привет! Сейчас {replies.clock_words(CONFIG.now().hour, CONFIG.now().minute, 'nom')}. "
                                     "На какое время поставить будильник?")
    pcm = _models["tts"].synth(text, speaker)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return Response(buf.getvalue(), media_type="audio/wav")


@app.get("/v1/health")
def health(request: Request) -> dict:
    if not _authorized(request):
        return {"ok": bool(_models), "version": __version__}
    llm = _local_llm()
    return {"ok": bool(_models), "version": __version__, "stt": CONFIG.stt_model, "llm": bool(llm and llm.available()),
            "cloud": CONFIG.cloud_model if _cloud_llm() else "",
            "tts": CONFIG.tts_speaker, "tz": CONFIG.tz, "city": CONFIG.city}
