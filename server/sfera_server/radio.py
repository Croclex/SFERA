"""Интернет-радио: список станций, поиск по каталогу Radio Browser и поток
для колонки.

Колонка не раскодирует MP3 и AAC сама: сервер открывает поток станции
(PyAV — тот же ffmpeg, что у faster-whisper), сводит в моно 16 кГц,
выравнивает громкость и отдаёт µ-law — 16 КБ/с, это проходит и через
интернет (у платы ~33 КБ/с).

Ссылки на потоки не зашиты: у станции хранится её id в каталоге
https://www.radio-browser.info, свежая ссылка берётся перед включением
(адреса потоков меняются), а сохранённая — запасная.
"""

import re
import threading
import time
import urllib.parse
from collections.abc import Iterator

import httpx
import numpy as np

from . import mulaw

RATE = 16000
CHUNK = RATE // 10  # 100 мс на кусок потока
USER_AGENT = "SFERA-speaker/1.0"
MIRRORS = ("https://de1.api.radio-browser.info", "https://de2.api.radio-browser.info",
           "https://all.api.radio-browser.info")

# Стартовый список: русскоязычные станции, популярные в каталоге.
# keys — как станцию называют голосом: варианты, в каждом — начала слов,
# которые все должны быть во фразе. say — как назвать в ответе («Включаю …»).
DEFAULT_STATIONS = [
    {"id": "e23a948f-b571-49be-85a2-4f6df822fc00", "name": "Европа Плюс", "say": "Европу Плюс",
     "keys": [["европ", "плюс"]], "url": "http://ep128server.streamr.ru:8030/ep128"},
    {"id": "033fe547-b71c-4ea0-8274-e6522444629c", "name": "Русское Радио", "say": "Русское Радио",
     "keys": [["русск", "радио"]], "url": "https://rusradio.hostingradio.ru/rusradio96.aacp"},
    {"id": "961662de-0601-11e8-ae97-52543be04c81", "name": "Ретро FM", "say": "Ретро эф эм",
     "keys": [["ретро"]], "url": "http://retroserver.streamr.ru:8043/retro128"},
    {"id": "960b1967-0601-11e8-ae97-52543be04c81", "name": "Наше Радио", "say": "Наше Радио",
     "keys": [["наше", "радио"], ["нашего", "радио"]], "url": "http://nashe1.hostingradio.ru/nashe-128.mp3"},
    {"id": "961e5274-0601-11e8-ae97-52543be04c81", "name": "Дорожное радио", "say": "Дорожное радио",
     "keys": [["дорожн"]], "url": "http://dorognoe.hostingradio.ru:8000/dorognoe"},
    {"id": "960de706-0601-11e8-ae97-52543be04c81", "name": "Радио Шансон", "say": "радио Шансон",
     "keys": [["шансон"]], "url": "http://chanson.hostingradio.ru:8041/chanson128.mp3"},
    {"id": "87008f72-3741-11ea-8dd7-52543be04c81", "name": "DFM", "say": "Ди эф эм",
     "keys": [["dfm"], ["дфм"], ["ди", "фм"], ["ди", "эф", "эм"], ["диф"]],
     "url": "https://dfm.hostingradio.ru/dfm96.aacp"},
    {"id": "6ffa5e26-6d29-4f77-82ba-41a5fd24400b", "name": "Радио Рекорд Russian Mix", "say": "радио Рекорд",
     "keys": [["рекорд"]], "url": "http://radiorecord.hostingradio.ru/rus96.aacp"},
    {"id": "9614aa8d-0601-11e8-ae97-52543be04c81", "name": "Маяк", "say": "радио Маяк",
     "keys": [["маяк"]], "url": "http://icecast.vgtrk.cdnvideo.ru/mayakfm_mp3_192kbps"},
    {"id": "e3d8f94f-156e-11e9-a80b-52543be04c81", "name": "Вести FM", "say": "Вести эф эм",
     "keys": [["вести"]], "url": "http://icecast.vgtrk.cdnvideo.ru/vestifm"},
    {"id": "518d02e0-9301-4358-bf25-4ed57372fd2d", "name": "Instrumental Jazz", "say": "джаз",
     "keys": [["джаз"], ["jazz"]], "url": "https://jfm1.hostingradio.ru:14536/ijstream.mp3"},
    {"id": "96266006-0601-11e8-ae97-52543be04c81", "name": "Радио Книга", "say": "Радио Книга",
     "keys": [["книг"]], "url": "http://bookradio.hostingradio.ru:8069/fm"},
]

# Список станций (меняется со страницы /settings, хранится в settings.json)
# и последняя включённая — «Включи радио» без названия
STATIONS: list[dict] = [dict(s) for s in DEFAULT_STATIONS]
LAST: str = ""

_lock = threading.Lock()


# --- Названия станций во фразе ----------------------------------------------------
def words(text: str) -> list[str]:
    text = text.lower().replace("ё", "е")
    return re.findall(r"[a-zа-я0-9]+", text)


GENERIC = {"радио", "радиостанция", "радиостанцию", "fm", "фм", "станция", "станцию", "the", "online", "онлайн"}


def auto_keys(name: str) -> list[list[str]]:
    """Как звать голосом станцию, добавленную со страницы: начала значимых
    слов названия («Радио Монте-Карло» → «монте», «кар…»)."""
    ws = [w for w in words(name) if w not in GENERIC] or words(name)
    return [[w if len(w) <= 4 else w[:max(4, len(w) - 2)] for w in ws[:3]]] if ws else []


def _keys(st: dict) -> list[list[str]]:
    return st.get("keys") or auto_keys(st.get("name", ""))


def match(text: str, stations: list[dict] | None = None) -> dict | None:
    """Станция из списка, названная во фразе: все начала слов одного из
    вариантов есть во фразе. Из нескольких — с самым длинным вариантом."""
    ws = words(text)
    best, score = None, 0
    for st in stations if stations is not None else STATIONS:
        for variant in _keys(st):
            if variant and all(any(w.startswith(k) for w in ws) for k in variant):
                n = sum(len(k) for k in variant)
                if n > score:
                    best, score = st, n
    return best


def by_id(sid: str) -> dict | None:
    return next((s for s in STATIONS if s["id"] == sid), None)


def next_after(sid: str) -> dict | None:
    if not STATIONS:
        return None
    i = next((k for k, s in enumerate(STATIONS) if s["id"] == sid), -1)
    return STATIONS[(i + 1) % len(STATIONS)]


def say_name(st: dict) -> str:
    return st.get("say") or f"радиостанцию {st['name']}"


# --- Каталог Radio Browser ---------------------------------------------------------
def _api(path: str, timeout: float = 6) -> object:
    err = None
    for base in MIRRORS:
        try:
            r = httpx.get(base + path, headers={"User-Agent": USER_AGENT}, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # зеркало недоступно — следующее
            err = e
    raise RuntimeError(f"каталог радио недоступен: {err}")


def search(query: str, limit: int = 8) -> list[dict]:
    """Поиск по каталогу: самые популярные рабочие станции с этим названием."""
    q = urllib.parse.urlencode({"name": query, "order": "votes", "reverse": "true", "limit": limit,
                                "hidebroken": "true"})
    out = []
    for s in _api("/json/stations/search?" + q):
        if s.get("url_resolved") or s.get("url"):
            out.append({"id": s["stationuuid"], "name": s["name"].strip(), "codec": s.get("codec", ""),
                        "bitrate": s.get("bitrate", 0), "country": s.get("countrycode", ""),
                        "url": s.get("url_resolved") or s.get("url")})
    return out


_url_cache: dict[str, tuple[float, str]] = {}
URL_TTL_S = 3600


def resolve(st: dict) -> str:
    """Свежая ссылка на поток (каталог заодно считает включение станции);
    каталог недоступен — сохранённая."""
    sid = st.get("id", "")
    hit = _url_cache.get(sid)
    if hit and time.time() - hit[0] < URL_TTL_S:
        return hit[1]
    url = ""
    if sid:
        try:
            j = _api(f"/json/url/{urllib.parse.quote(sid)}", timeout=4)
            url = (j or {}).get("url", "") if isinstance(j, dict) else ""
        except Exception as e:
            print(f"[RADIO] {e} — беру сохранённую ссылку", flush=True)
    url = url or st.get("url", "")
    if url:
        _url_cache[sid] = (time.time(), url)
    return url


# --- Выбор станции по фразе -----------------------------------------------------------
def choose(intent: str, query: str, text: str = "") -> dict | None:
    """radio_play / radio_next → станция: из списка по названию (во всей
    фразе text: «включи Русское радио»), иначе из каталога по query (фраза без
    глаголов); без названия — последняя (или первая в списке)."""
    if intent == "radio_next":
        return next_after(LAST)
    st = match(text or query)
    if st:
        return st
    if query.strip():
        try:
            # «радиобизнеса» → «бизнеса»: не нашлось — без окончаний
            found = search(query, 1)
            short = re.sub(r"(?<=\w{4})[аеиоуыэюя]\b", "", query)
            if not found and short != query:
                found = search(short, 1)
        except Exception as e:
            print(f"[RADIO] поиск «{query}»: {e}", flush=True)
            return None
        return found[0] if found else None
    return by_id(LAST) or (STATIONS[0] if STATIONS else None)


def remember(st: dict) -> None:
    """Последняя станция; найденная в каталоге запоминается для потока."""
    global LAST
    LAST = st["id"]
    if not by_id(st["id"]):
        _extra[st["id"]] = st


_extra: dict[str, dict] = {}  # станции из каталога, которых нет в списке


def lookup(sid: str) -> dict | None:
    return by_id(sid) or _extra.get(sid)


# --- Поток для колонки ---------------------------------------------------------------
class Leveler:
    """Выравнивание громкости: радио обычно громче голоса колонки, а станции
    — разные. Усиление плавно тянется к целевой громкости, пики срезаются
    мягко."""

    def __init__(self, target_rms: float = 3300.0, max_gain: float = 6.0):
        self.target = target_rms
        self.max_gain = max_gain
        self.gain = 1.0

    def __call__(self, pcm: np.ndarray) -> np.ndarray:
        x = pcm.astype(np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        if rms > 50:  # тишину не раскачиваем
            want = min(self.target / rms, self.max_gain)
            # громче — быстро, тише — медленно: громкий кусок не бьёт по ушам
            k = 0.5 if want < self.gain else 0.05
            self.gain += (want - self.gain) * k
        y = x * self.gain
        y = np.tanh(y / 30000.0) * 30000.0  # мягкий ограничитель
        return y.astype(np.int16)


# Одна колонка — один поток: новый запрос с того же адреса останавливает
# старый (плата переподключилась, а прежний ещё не заметил обрыва)
_current: dict[str, int] = {}


class StationDown(Exception):
    """Станция не открылась ни по свежей, ни по сохранённой ссылке."""


def _open(url: str):
    import av  # тяжёлый модуль — только когда радио включают
    return av.open(url, timeout=(10, 15), options={"user_agent": USER_AGENT})


def open_station(st: dict) -> tuple[object, str]:
    """Открыть поток станции до ответа колонке: мёртвая станция — StationDown
    (колонка получит ошибку и скажет об этом), а не пустой поток, к которому
    она переподключалась бы без конца. Пробует свежую ссылку из каталога,
    потом сохранённую."""
    urls = []
    for u in (resolve(st), st.get("url", "")):
        if u and u not in urls:
            urls.append(u)
    errors = []
    for u in urls:
        try:
            return _open(u), u
        except Exception as e:
            errors.append(f"{u}: {e}")
            print(f"[RADIO] не открылась: {u} — {e}", flush=True)
    _url_cache.pop(st.get("id", ""), None)  # в следующий раз — снова спросить каталог
    raise StationDown("; ".join(errors) or "нет ссылки на поток")


# Когда колонке последний раз отдан звук радио. Пока она слушает фразу, радио
# играет тише, но поток не прерывается
_heard_at = 0.0
HEARD_S = 5


def heard_recently() -> bool:
    return bool(_heard_at) and time.monotonic() - _heard_at < HEARD_S


def stopped() -> None:
    """Радио выключили голосом: следующее «Ключи радио» — уже «включи»."""
    global _heard_at
    _heard_at = 0.0


def stream(url: str, client: str = "", retries: int = 3, container=None) -> Iterator[bytes]:
    """Бесконечный поток µ-law 16 кГц моно по 100 мс. container — уже
    открытый open_station. Обрыв у станции — до retries переподключений,
    потом конец (колонка переподключится сама)."""
    global _heard_at
    with _lock:
        token = _current.get(client, 0) + 1
        _current[client] = token
    level = Leveler()
    buf = np.zeros(0, dtype=np.int16)
    fails = 0
    while fails <= retries:
        try:
            if container is None:
                container = _open(url)
            audio = container.streams.audio[0]
            import av
            resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
            print(f"[RADIO] поток открыт: {audio.codec_context.name} {audio.rate} Гц ← {url}", flush=True)
            for frame in container.decode(audio):
                for out in resampler.resample(frame):
                    buf = np.concatenate([buf, out.to_ndarray().reshape(-1)])
                while buf.size >= CHUNK:
                    if _current.get(client) != token:
                        return
                    piece, buf = buf[:CHUNK], buf[CHUNK:]
                    _heard_at = time.monotonic()
                    yield mulaw.encode(level(piece).astype("<i2").tobytes())
                    fails = 0
            print("[RADIO] станция закончила поток", flush=True)
        except GeneratorExit:
            return
        except Exception as e:
            print(f"[RADIO] ошибка потока: {e}", flush=True)
        finally:
            if container is not None:
                container.close()
                container = None
        fails += 1
        if _current.get(client) != token:
            return
        time.sleep(2)


# --- Хранение (settings.json, runtime.py) --------------------------------------------
def export() -> dict:
    return {"radio_stations": STATIONS, "radio_last": LAST}


def load(data: dict) -> None:
    global STATIONS, LAST
    sts = data.get("radio_stations")
    if isinstance(sts, list):
        clean = [s for s in (sanitize(x) for x in sts) if s]
        STATIONS = clean
    if isinstance(data.get("radio_last"), str):
        LAST = data["radio_last"]


def sanitize(s: object) -> dict | None:
    """Станция со страницы: id и название обязательны, остальное — как есть,
    если похоже на правду."""
    if not isinstance(s, dict):
        return None
    sid, name = str(s.get("id", "")).strip(), str(s.get("name", "")).strip()
    if not sid or not name or len(sid) > 64 or len(name) > 80:
        return None
    out = {"id": sid, "name": name}
    default = next((d for d in DEFAULT_STATIONS if d["id"] == sid), None)
    if default:  # свои варианты названий и ответ для стартовых станций
        out.update({k: default[k] for k in ("say", "keys")})
    url = str(s.get("url", "") or (default or {}).get("url", "")).strip()
    if url.startswith(("http://", "https://")) and len(url) < 400:
        out["url"] = url
    return out
