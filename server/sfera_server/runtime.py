"""Настройки, которые меняются со страницы /settings без перезапуска.

Хранятся в settings.json рядом с моделями (том Docker models) и
переопределяют значения из .env. Применяются к CONFIG сразу.
"""

import json
import os
from functools import lru_cache
from zoneinfo import ZoneInfo

from . import radio
from .config import CONFIG

EDITABLE = ("city", "tz", "tts_speaker", "llm_model", "cloud_model", "stt_model")
FLAGS = ("llm_enabled", "cloud_enabled")  # да / нет
SPEAKERS = ["xenia", "baya", "kseniya", "aidar", "eugene"]
STT_MODELS = ["tiny", "base", "small", "medium", "large-v3-turbo"]
TZ_SUGGESTIONS = ["Asia/Tbilisi", "Europe/Moscow", "Europe/Kaliningrad", "Europe/Samara", "Asia/Yekaterinburg",
                  "Asia/Novosibirsk", "Asia/Vladivostok", "Europe/Istanbul", "Asia/Yerevan", "Asia/Baku",
                  "Europe/Minsk", "Europe/Kyiv", "Europe/Berlin", "Europe/London", "Asia/Dubai", "UTC"]


def path() -> str:
    return os.path.join(CONFIG.models_dir, "settings.json")


def current() -> dict:
    return {k: getattr(CONFIG, k) for k in EDITABLE + FLAGS}


def load() -> None:
    """Применить сохранённые настройки (при старте сервера)."""
    try:
        with open(path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    for k in EDITABLE:
        # cloud_model может быть пустой строкой: облачную ещё не выбирали
        if isinstance(data.get(k), str) and (data[k].strip() or k == "cloud_model"):
            setattr(CONFIG, k, data[k].strip())
    for k in FLAGS:
        if isinstance(data.get(k), bool):
            setattr(CONFIG, k, data[k])
    if isinstance(data.get("tg_token"), str) and data["tg_token"].strip():
        CONFIG.tg_token = data["tg_token"].strip()
    if isinstance(data.get("tg_admin"), int) and data["tg_admin"]:
        CONFIG.tg_admin = data["tg_admin"]
    radio.load(data)
    print(f"[SFERA] настройки со страницы /settings: {current()}, станций радио {len(radio.STATIONS)}", flush=True)


def save() -> None:
    os.makedirs(CONFIG.models_dir, exist_ok=True)
    tmp = path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({**current(), "tg_token": CONFIG.tg_token, "tg_admin": CONFIG.tg_admin, **radio.export()}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path())


def valid_tz(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return False


@lru_cache(maxsize=32)
def posix_tz(name: str) -> str:
    """IANA → POSIX TZ для платы («Asia/Tbilisi» → «<+04>-4»): последняя
    строка файла базы часовых поясов (TZif v2+). Пусто, если не нашлось."""
    data = b""
    try:
        import importlib.resources as res
        data = res.files("tzdata.zoneinfo").joinpath(name).read_bytes()
    except Exception:
        try:
            with open(os.path.join("/usr/share/zoneinfo", name), "rb") as f:
                data = f.read()
        except OSError:
            return ""
    lines = data.rstrip(b"\n").rsplit(b"\n", 1)
    return lines[-1].decode("ascii", "replace") if len(lines) == 2 and data.startswith(b"TZif") else ""
