# Сервер SFERA (MiniPC)

Принимает от колонки записанную фразу, распознаёт речь, понимает команду и отвечает голосом. Всё работает локально на MiniPC; в интернет ходит только за погодой (Open-Meteo) и один раз за моделями при первом запуске.

```
колонка ──PCM──▶ Whisper (речь → текст) ──▶ правила ──▶ LLM, если правила не поняли
                                                │
колонка ◀──PCM── Silero (текст → голос) ◀── ответ ◀── погода (Open-Meteo)
```

Протокол обмена с колонкой: [docs/PROTOCOL.md](../docs/PROTOCOL.md).

## Установка на MiniPC (Ubuntu/Debian)

1. Docker (один раз):
   ```bash
   sudo apt update && sudo apt install -y docker.io docker-compose-v2 git
   sudo usermod -aG docker $USER   # затем перелогиньтесь
   ```
2. Ollama для LLM (один раз) и модель:
   ```bash
   curl -fsSL https://ollama.com/install.sh | sh
   ollama pull qwen2.5:7b          # модель из SFERA_LLM_MODEL в .env
   ```
   Встроенная видеокарта AMD (Radeon 780M и т. п.) по умолчанию не используется. Включить:
   `sudo systemctl edit ollama` → в секцию `[Service]` строку `Environment="OLLAMA_IGPU_ENABLE=1"`,
   затем `sudo systemctl restart ollama`. Без Ollama в системе её можно запустить в Docker:
   `docker compose --profile ollama up -d --build` вместо команды из шага 4.
3. Код: заберите репозиторий SFERA через git и перейдите в папку сервера:
   ```bash
   cd SFERA/server
   cp .env.example .env            # при желании поправьте настройки
   ```
4. Запуск:
   ```bash
   docker compose up -d --build
   ```
   Первый запуск долгий: сборка образа, затем скачивание моделей (Whisper, Silero). Ход загрузки: `docker compose logs -f`. Готовность — строка `[SFERA] модели загружены`.
5. Проверка (с MiniPC или с любого компьютера в сети):
   ```bash
   curl http://localhost:8765/v1/health
   python3 tools/send.py http://localhost:8765 --text "поставь будильник на семь тридцать утра"
   python3 tools/send.py http://localhost:8765 --weather now
   ```
6. Если включён файрвол, откройте порт для колонки: `sudo ufw allow 8765/tcp`. Сервер работает в сети хоста, поэтому ufw для него действует (порт LLM 11434 наружу не открыт).

Сервер стартует сам после перезагрузки MiniPC (`restart: unless-stopped`).

## Выбор модели распознавания

Скорость Whisper сильно зависит от процессора. Замер на самом MiniPC:

```bash
docker compose exec sfera python -m sfera_server.bench small medium large-v3-turbo
```

Он синтезирует 60 тестовых фраз с шумом и печатает для каждой модели точность и время на фразу. Возьмите самую точную модель, у которой медиана укладывается в 1,5–2 с, впишите в `.env` (`SFERA_STT_MODEL=…`) и выполните `docker compose up -d`.

## Настройки (`.env`)

| Переменная | По умолчанию | Что это |
|---|---|---|
| `SFERA_TZ` | `Asia/Tbilisi` | часовой пояс для будильников, «сегодня/завтра», времени |
| `SFERA_CITY` | `Тбилиси` | город для погоды, если в фразе его нет |
| `SFERA_STT_MODEL` | `small` | модель Whisper |
| `SFERA_STT_PROMPT` | — | слова-подсказки: свои города, имена |
| `SFERA_LLM` | `1` | `0` — без LLM (только правила) |
| `SFERA_LLM_MODEL` | `qwen2.5:7b` | `qwen2.5:3b` вдвое быстрее, но хуже понимает |
| `SFERA_TTS_SPEAKER` | `xenia` | голос ответов, как во flash колонки |

## Что понимает

Правила (быстро, без LLM):
- **Будильник:** «поставь будильник на семь тридцать» (24 часа: 07:30), «на восемь вечера», «на полвосьмого утра», «на без пятнадцати восемь», «разбуди меня через двадцать минут», «на завтра на шесть». Если время уже прошло — на завтра.
- **Таймер:** «на пять минут», «на полтора часа», «на час двадцать», «на две с половиной минуты».
- **Напоминание:** «напомни купить хлеб в семь вечера», «напомни позвонить маме через час».
- **Погода:** «какая завтра погода в Москве», «сколько градусов за окном».
- **Время, дата, громкость, музыка** (музыка пока отвечает, что не подключена).

Всё остальное разбирает LLM: другие формулировки тех же команд и свободные вопросы (короткий ответ голосом).

## Разработка без Docker

```bash
python3 -m venv .venv && .venv/bin/pip install torch -r requirements.txt pytest
.venv/bin/python -m pytest -q                    # тесты правил
.venv/bin/uvicorn sfera_server.app:app --port 8765
```
