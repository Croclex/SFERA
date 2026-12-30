"""Настройки сервера из переменных окружения (docker-compose.yml, .env)."""

import os
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default).strip()


@dataclass
class Config:
    # city, tz, tts_speaker, llm_model, cloud_model, stt_model меняются на лету со страницы
    # /settings (runtime.py) и сохраняются в settings.json
    tz: str = _env("SFERA_TZ", "Asia/Tbilisi")
    # Ключ доступа: если задан, каждый запрос должен нести заголовок X-Sfera-Key
    # (обязательно, когда сервер опубликован в интернет через Tailscale Funnel)
    key: str = _env("SFERA_KEY", "")
    city: str = _env("SFERA_CITY", "Батуми")
    # Память разговора для LLM (sfera_server/dialog.py): сколько секунд паузы
    # её стирают и сколько последних пар «вопрос — ответ» передаются модели
    dialog_ttl: int = int(_env("SFERA_DIALOG_TTL", "300"))
    dialog_turns: int = int(_env("SFERA_DIALOG_TURNS", "6"))
    models_dir: str = _env("SFERA_MODELS_DIR", os.path.join(os.path.dirname(__file__), "..", "models"))
    plugins_dir: str = _env("SFERA_PLUGINS", os.path.join(os.path.dirname(__file__), "..", "plugins"))
    # Распознавание речи (faster-whisper): tiny, base, small, medium, large-v3-turbo
    stt_model: str = _env("SFERA_STT_MODEL", "small")
    stt_compute: str = _env("SFERA_STT_COMPUTE", "int8")
    stt_threads: int = int(_env("SFERA_STT_THREADS", "0"))  # 0 — все ядра
    stt_beam: int = int(_env("SFERA_STT_BEAM", "1"))
    stt_prompt: str = _env("SFERA_STT_PROMPT", "")  # доп. подсказка: свои города, имена
    # LLM через Ollama: запасной разбор фраз и свободные ответы. Включается и
    # выключается и на странице /settings
    llm_enabled: bool = _env("SFERA_LLM", "1") == "1"
    llm_url: str = _env("SFERA_LLM_URL", "http://localhost:11434")
    llm_model: str = _env("SFERA_LLM_MODEL", "gemma4:12b")
    llm_timeout: float = float(_env("SFERA_LLM_TIMEOUT", "30"))
    llm_keep_alive: str = _env("SFERA_LLM_KEEP_ALIVE", "24h")
    # Облачная LLM (Google Gemini, cloud.py): ключ из AI Studio и модель.
    # Модель пустая или выключена на странице /settings — облако не
    # используется. Включённая отвечает
    # первой, локальная из Ollama — если облако не ответило
    gemini_key: str = _env("SFERA_GEMINI_KEY", "")
    cloud_model: str = _env("SFERA_CLOUD_MODEL", "")
    cloud_enabled: bool = True
    cloud_timeout: float = float(_env("SFERA_CLOUD_TIMEOUT", "10"))
    # Облако молчит дольше стольких секунд — параллельно спрашивается
    # локальная модель, ответ берётся от той, что ответит первой
    cloud_hedge: float = float(_env("SFERA_CLOUD_HEDGE", "3"))
    # Синтез ответов (Silero)
    tts_speaker: str = _env("SFERA_TTS_SPEAKER", "xenia")
    # Бот Telegram (telegram.py): токен от @BotFather и ID администратора.
    # Обычно задаются на странице /settings (settings.json), .env — запасной вариант
    tg_token: str = _env("SFERA_TG_TOKEN", "")
    tg_admin: int = int(_env("SFERA_TG_ADMIN", "0") or 0)
    audio_ttl_s: int = int(_env("SFERA_AUDIO_TTL", "3600"))

    def now(self) -> datetime:
        """Местное время без tzinfo (правила сравнивают часы и минуты)."""
        return datetime.now(ZoneInfo(self.tz)).replace(tzinfo=None)


CONFIG = Config()
