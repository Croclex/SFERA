"""Бот Telegram: уведомления от колонки и управление ею из чата.

Работает через long polling (getUpdates), поэтому не нужны ни webhook, ни
открытый наружу адрес: сервер сам ходит в api.telegram.org. Токен бота и ID
администратора задаются на странице /settings (хранятся в settings.json).
Бот отвечает только администратору; пока он не задан — любому пишет его ID,
чтобы его можно было вписать на странице.

Сообщения уходят простым текстом (без parse_mode): названия городов и
моделей не нужно экранировать, и разметку в них не подсунуть.

Колонка сама к боту не подключается: раз в BOARD_POLL_S она спрашивает
сервер (POST /v1/board), нет ли для неё команды, и сообщает о себе. Первое
такое сообщение после включения — «СФЕРА на связи!».
"""

import threading
import time
from dataclasses import dataclass, field

import httpx

API = "https://api.telegram.org/bot{token}/{method}"
POLL_TIMEOUT_S = 25      # long polling: Telegram держит запрос до появления сообщения
BOARD_POLL_S = 30        # как часто колонка спрашивает сервер (include/config.h: BOARD_POLL_MS)
BOARD_OFFLINE_S = 80     # дольше молчит — считаем, что не на связи

COMMANDS = [
    ("status", "Колонка на связи? Версия прошивки"),
    ("update", "Обновить прошивку колонки с GitHub"),
    ("settings", "Текущие настройки"),
    ("set", "Изменить настройку: /set город Тбилиси"),
    ("aec", "Подавление эха: /aec замер, /aec вкл, /aec выкл"),
    ("help", "Что умеет бот"),
]

# /set <имя> <значение>: русские и английские имена → ключ настройки
ALIASES = {
    "город": "city", "city": "city",
    "пояс": "tz", "часовой": "tz", "tz": "tz",
    "голос": "tts_speaker", "voice": "tts_speaker", "tts_speaker": "tts_speaker",
    "распознавание": "stt_model", "stt": "stt_model", "whisper": "stt_model", "stt_model": "stt_model",
    "llm": "llm_model", "модель": "llm_model", "llm_model": "llm_model",
    "облако": "cloud_model", "cloud": "cloud_model", "gemini": "cloud_model", "cloud_model": "cloud_model",
}
TITLES = {"city": "Город", "tz": "Часовой пояс", "tts_speaker": "Голос", "stt_model": "Распознавание речи",
          "llm_model": "Модель LLM", "cloud_model": "Облачная модель"}
SET_NAMES = {"city": "город", "tz": "пояс", "tts_speaker": "голос", "stt_model": "распознавание",
             "llm_model": "llm", "cloud_model": "облако"}
OFF_WORDS = ("нет", "выкл", "выключить", "off", "none", "-")
ON_WORDS = ("да", "вкл", "включить", "on")
# Модели с выключателем: настройка → (флаг, название)
SWITCHES = {"llm_model": ("llm_enabled", "локальная модель"), "cloud_model": ("cloud_enabled", "облачная модель")}
# /aec <действие>
AEC_ACTIONS = {"замер": "cal", "замерить": "cal", "cal": "cal", "калибровка": "cal",
               "вкл": "on", "включить": "on", "on": "on", "выкл": "off", "выключить": "off", "off": "off",
               "задержка": "delay", "delay": "delay"}


@dataclass
class BoardState:
    """Что сервер знает о колонке по её опросам /v1/board."""
    last_seen: float = 0.0
    version: str = ""
    env: str = ""
    ip: str = ""
    pending: str = ""          # команда, которую колонка заберёт при следующем опросе
    update_from: str = ""      # версия, с которой просили обновиться (для «обновилась до …»)
    # Подавление эха (страница настроек): что колонка сообщила, команда для неё
    # и до какого времени опрашивать чаще (страница открыта)
    aec: dict = field(default_factory=dict)
    aec_cmd: dict = field(default_factory=dict)
    watch_until: float = 0.0
    # Команда AEC из бота: "" или действие; delivered — колонка её забрала,
    # следующий отчёт колонки — результат, его бот пришлёт в чат
    aec_watch: str = ""
    aec_delivered: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    def online(self) -> bool:
        return self.last_seen and time.time() - self.last_seen < BOARD_OFFLINE_S


AEC_POLL_S = 2          # как часто колонка опрашивает сервер, пока открыта страница
AEC_WATCH_S = 20        # сколько после последнего запроса страницы
AEC_MAX_DELAY_MS = 300  # как AEC_MAX_DELAY_MS в include/config.h
_AEC_STATES = {"idle", "measuring", "ok", "failed"}


def _aec_state(raw: dict) -> dict:
    """Только известные поля нужного типа — это уходит на страницу."""
    def num(v, lo, hi):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi else None
    state = raw.get("state") if raw.get("state") in _AEC_STATES else "idle"
    return {"available": bool(raw.get("available", True)), "on": bool(raw.get("on")),
            "delay_ms": num(raw.get("delay_ms"), -1, 10000), "quality": num(raw.get("quality"), 0, 1),
            "erle_db": num(raw.get("erle_db"), -100, 100), "state": state,
            "error": str(raw.get("error") or "")[:120]}


def _aec_text(a: dict, action: str = "") -> str:
    """Состояние подавления эха для чата."""
    if not a.get("available", True):
        return "Подавление эха на колонке не запустилось (нет памяти)."
    if action == "cal" and a.get("state") == "failed":
        return f"Замер не удался: {a.get('error') or 'причина неизвестна'}. Подавление эха — как было."
    d = a.get("delay_ms")
    lines = [("Замер готов. " if action == "cal" else "") +
             ("Подавление эха включено." if a.get("on") else "Подавление эха выключено.")]
    lines.append(f"Задержка: {d} мс" if isinstance(d, (int, float)) and d >= 0 else "Задержка не замерена")
    if a.get("quality"):
        lines.append(f"Уверенность замера: {round(a['quality'] * 100)}%")
    if a.get("erle_db"):
        lines.append(f"Эхо тише на {a['erle_db']} дБ")
    if a.get("state") == "failed" and a.get("error") and action != "cal":
        lines.append(f"Последний замер не удался: {a['error']}")
    if a.get("state") == "measuring":
        lines.append("Сейчас идёт замер.")
    return "\n".join(lines)


def _ago(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s} с назад"
    if s < 3600:
        return f"{s // 60} мин назад"
    return f"{s // 3600} ч {s % 3600 // 60} мин назад"


class Bot:
    """settings_get() → (значения, варианты); settings_set(dict) → список
    изменённых названий или ValueError с понятным текстом."""

    def __init__(self, settings_get, settings_set, client: httpx.Client | None = None):
        self.settings_get = settings_get
        self.settings_set = settings_set
        self.board = BoardState()
        self.token = ""
        self.admin = 0
        self._client = client or httpx.Client(timeout=POLL_TIMEOUT_S + 10)
        self._gen = 0          # меняется при смене токена: старый цикл опроса завершается
        self._lock = threading.Lock()

    # --- Настройка -----------------------------------------------------------

    def configure(self, token: str, admin: int) -> None:
        """Новый токен — перезапустить опрос Telegram; пустой — бот выключен."""
        with self._lock:
            self.admin = admin
            if token == self.token:
                return
            self.token = token
            self._gen += 1
            gen = self._gen
        if token:
            threading.Thread(target=self._loop, args=(gen, token), daemon=True, name="telegram").start()

    # --- Telegram API ----------------------------------------------------------

    def _call(self, token: str, method: str, http_timeout: float = 15, **params) -> dict:
        r = self._client.post(API.format(token=token, method=method), json=params, timeout=http_timeout)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"{r.status_code} {data.get('description', '')}".strip())
        return data

    def send(self, text: str, chat_id: int | None = None) -> bool:
        """Сообщение администратору (или в chat_id). False — бот не настроен или ошибка."""
        token, chat = self.token, chat_id or self.admin
        if not token or not chat:
            return False
        try:
            self._call(token, "sendMessage", chat_id=chat, text=text[:4000])
            return True
        except Exception as e:
            print(f"[TG] не отправилось: {e}", flush=True)
            return False

    def notify(self, text: str) -> None:
        """Как send, но в фоне: ответ колонке не ждёт Telegram."""
        if self.token and self.admin:
            threading.Thread(target=self.send, args=(text,), daemon=True).start()

    def _loop(self, gen: int, token: str) -> None:
        offset = 0
        try:
            me = self._call(token, "getMe")["result"]
            print(f"[TG] бот @{me.get('username')} запущен", flush=True)
            self._call(token, "setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
        except Exception as e:
            print(f"[TG] токен не подошёл или нет связи с Telegram: {e}", flush=True)
        while gen == self._gen:
            try:
                updates = self._call(token, "getUpdates", http_timeout=POLL_TIMEOUT_S + 10, offset=offset,
                                     timeout=POLL_TIMEOUT_S, allowed_updates=["message"])["result"]
            except Exception as e:
                if gen != self._gen:
                    break
                print(f"[TG] getUpdates: {e}", flush=True)
                # 401 — неверный токен: не долбить Telegram, ждать нового со страницы
                time.sleep(60 if "401" in str(e) else 10)
                continue
            for u in updates:
                offset = max(offset, u["update_id"] + 1)
                if gen != self._gen:
                    break
                try:
                    self._on_message(u.get("message") or {})
                except Exception as e:  # одна кривая команда не должна ронять бота
                    print(f"[TG] ошибка обработки: {e}", flush=True)
        print("[TG] опрос остановлен", flush=True)

    # --- Команды ---------------------------------------------------------------

    def _on_message(self, msg: dict) -> None:
        text = (msg.get("text") or "").strip()
        chat = (msg.get("chat") or {}).get("id")
        user = (msg.get("from") or {}).get("id")
        if not text or not chat or not user or (msg.get("chat") or {}).get("type") != "private":
            return
        reply = self.handle(user, text)
        if reply:
            self.send(reply, chat)

    def handle(self, user: int, text: str) -> str | None:
        """Ответ на сообщение пользователя user (None — промолчать)."""
        if not self.admin:
            return (f"Ваш ID в Telegram: {user}\n\nВпишите его на странице настроек Сферы в поле "
                    "«Администратор» — после этого бот будет отвечать только вам.")
        if user != self.admin:
            print(f"[TG] сообщение не от администратора (ID {user}) — без ответа", flush=True)
            return None
        cmd, _, arg = text.partition(" ")
        cmd = cmd.lower().split("@")[0].lstrip("/")
        arg = arg.strip()
        if cmd in ("start", "help", "помощь"):
            return self._help()
        if cmd == "status":
            return self._status()
        if cmd == "update":
            return self._update()
        if cmd == "settings":
            return self._settings()
        if cmd == "set":
            return self._set(arg)
        if cmd == "aec":
            return self._aec(arg)
        return "Не знаю такой команды.\n\n" + self._help()

    def _help(self) -> str:
        lines = ["Команды:"] + [f"/{c} — {d}" for c, d in COMMANDS]
        return "\n".join(lines)

    def _status(self) -> str:
        b = self.board
        if not b.last_seen:
            return "Колонка ещё ни разу не выходила на связь с тех пор, как запущен сервер."
        state = "на связи" if b.online() else "не на связи"
        return (f"Колонка {state}: последний раз {_ago(time.time() - b.last_seen)}.\n"
                f"Прошивка {b.version or '?'} ({b.env or '?'}), IP {b.ip or '?'}.")

    def _update(self) -> str:
        b = self.board
        with b.lock:
            b.pending = "update"
            b.update_from = b.version
        if b.online():
            return ("Передаю колонке: проверить обновление на GitHub. Она заберёт команду в течение "
                    f"{BOARD_POLL_S} с и напишет, что нашла.")
        return "Колонка сейчас не на связи. Команда дождётся её: обновлюсь, как только она появится."

    def _aec(self, arg: str) -> str:
        word, _, value = arg.partition(" ")
        if not word:
            b = self.board
            with b.lock:
                aec, online = dict(b.aec), b.online()
            if not online:
                return "Колонка не на связи."
            if not aec:
                return "Колонка ещё не прислала состояние подавления эха (нужна прошивка 0.0.14 или новее)."
            return _aec_text(aec) + ("\n\n/aec замер — замерить задержку (5 с шума, нужна тишина)\n"
                                     "/aec вкл, /aec выкл, /aec задержка 40")
        action = AEC_ACTIONS.get(word.lower())
        if not action:
            return "Не понял. /aec — состояние; /aec замер, /aec вкл, /aec выкл, /aec задержка 40"
        delay = None
        if action == "delay":
            try:
                delay = int(value.strip().removesuffix("мс").strip())
            except ValueError:
                return f"Задержка — целое число миллисекунд от 0 до {AEC_MAX_DELAY_MS}: /aec задержка 40"
        try:
            self.aec_command(action, delay, from_bot=True)
        except LookupError:
            return "Колонка не на связи — команду передать некому."
        except ValueError as e:
            return f"Не получилось: {e}."
        wait = f"Колонка заберёт команду в течение {BOARD_POLL_S} с"
        if action == "cal":
            return (f"{wait} и начнёт замер: 5 с шума из динамика — в комнате нужна тишина. "
                    "Результат пришлю.")
        return f"{wait}, результат пришлю."

    def _settings(self) -> str:
        values, _ = self.settings_get()
        lines = ["Настройки Сферы:"]
        for k, title in TITLES.items():
            v = values.get(k) or ("не используется" if k == "cloud_model" else "—")
            if k in SWITCHES and values.get(k) and values.get(SWITCHES[k][0]) is False:
                v += " — выключена"
            lines.append(f"• {title}: {v}  (/set {SET_NAMES[k]} …)")
        return "\n".join(lines)

    def _set(self, arg: str) -> str:
        name, _, value = arg.partition(" ")
        key = ALIASES.get(name.lower())
        value = value.strip()
        if not key:
            return self._set_help()
        values, options = self.settings_get()
        if not value:
            hint = ", ".join(options.get(key) or []) or "любое значение"
            return f"{TITLES[key]} сейчас: {values.get(key) or '—'}\nВарианты: {hint}\nПример: /set {SET_NAMES[key]} …"
        new = {key: value}
        if key in SWITCHES and value.lower() in OFF_WORDS + ON_WORDS:
            flag, title = SWITCHES[key]
            on = value.lower() in ON_WORDS
            state = "включена" if on else "выключена"
            try:
                changed = self.settings_set({flag: on})
            except ValueError as e:
                return f"Не получилось: {e}"
            return f"Готово: {title} {state}." if changed else f"{title.capitalize()} уже {state}."
        if key == "cloud_model":  # выбрали облачную — значит, и включили
            new["cloud_enabled"] = True
        try:
            changed = self.settings_set(new)
        except ValueError as e:
            return f"Не получилось: {e}"
        if not changed:
            return f"{TITLES[key]} уже {value}."
        return f"Готово: {TITLES[key].lower()} — {value}."

    def _set_help(self) -> str:
        return ("Как менять настройки: /set <что> <значение>\n"
                "• /set город Тбилиси\n"
                "• /set пояс Asia/Tbilisi\n"
                "• /set голос baya\n"
                "• /set распознавание medium\n"
                "• /set llm gemma4:12b  (или /set llm выкл, /set llm вкл)\n"
                "• /set облако gemini-2.5-flash  (или /set облако выкл, /set облако вкл)\n\n"
                "Варианты для любой настройки: /set голос — без значения.")

    # --- Колонка ---------------------------------------------------------------

    def board_poll(self, body: dict) -> dict:
        """POST /v1/board: колонка сообщает о себе и забирает команду."""
        b = self.board
        version = str(body.get("version") or "")[:32]
        with b.lock:
            b.last_seen = time.time()
            b.version, b.env, b.ip = version, str(body.get("env") or "")[:16], str(body.get("ip") or "")[:40]
            cmd, b.pending = b.pending, ""
            aec_cmd = {}
            aec_result = ""
            if isinstance(body.get("aec"), dict):
                b.aec = _aec_state(body["aec"])
                # Отчёт после того, как колонка забрала команду бота: замер — когда
                # кончился, остальное — сразу
                if b.aec_watch and b.aec_delivered and (b.aec_watch != "cal" or b.aec["state"] in ("ok", "failed")):
                    aec_result = _aec_text(b.aec, b.aec_watch)
                    b.aec_watch, b.aec_delivered = "", False
            if not cmd:
                aec_cmd, b.aec_cmd = b.aec_cmd, {}
                if aec_cmd and b.aec_watch:
                    b.aec_delivered = True
            fast = time.time() < b.watch_until
            update_from = b.update_from
            if body.get("online"):
                b.update_from = ""
        if body.get("online"):
            if update_from and update_from != version:
                self.notify(f"СФЕРА на связи! Обновилась: {update_from} → {version}.")
            else:
                self.notify(f"СФЕРА на связи!\nПрошивка {version or '?'}, IP {b.ip or '?'}.")
        if aec_result:
            self.notify(aec_result)
        report = str(body.get("report") or "").strip()
        if report:
            self.notify(report[:500])
        ans: dict = {"cmd": cmd} if cmd else dict(aec_cmd)
        if fast:
            ans["next"] = AEC_POLL_S
        return ans

    def aec_view(self) -> dict:
        """GET /v1/aec: состояние подавления эха; колонка опрашивает сервер
        чаще, пока страница его спрашивает."""
        b = self.board
        with b.lock:
            b.watch_until = time.time() + AEC_WATCH_S
            return {"online": bool(b.online()), "aec": dict(b.aec), "pending": bool(b.aec_cmd)}

    def aec_command(self, action: str, delay_ms: int | None = None, from_bot: bool = False) -> None:
        """POST /v1/aec и /aec в боте: команда колонке — заберёт при следующем
        опросе. from_bot — прислать результат в чат."""
        cmd = {"cal": "aec_cal", "on": "aec_on", "off": "aec_off", "delay": "aec_delay"}.get(action)
        if not cmd:
            raise ValueError("неизвестное действие")
        b = self.board
        with b.lock:
            if not b.online():
                raise LookupError("колонка не на связи")
            b.aec_cmd = {"cmd": cmd}
            if cmd == "aec_delay":
                if delay_ms is None or not 0 <= delay_ms <= AEC_MAX_DELAY_MS:
                    raise ValueError(f"задержка — от 0 до {AEC_MAX_DELAY_MS} мс")
                b.aec_cmd["value"] = int(delay_ms)
            if cmd in ("aec_cal", "aec_delay"):
                b.aec["state"] = "measuring" if cmd == "aec_cal" else b.aec.get("state", "idle")
            b.watch_until = time.time() + AEC_WATCH_S
            b.aec_watch, b.aec_delivered = (action, False) if from_bot else ("", False)
