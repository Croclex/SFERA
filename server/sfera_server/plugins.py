"""Дополнения: свои ответы на свои фразы, без правок сервера.

Дополнение — файл `имя.py` или папка `имя/` с `__init__.py` в папке
SFERA_PLUGINS (server/plugins). В нём функция

    def answer(text: str, now: datetime) -> str | None

Её спрашивают раньше обычных правил: строка — готовый ответ колонки, None —
фраза не для дополнения. Необязательная строка ABOUT — что это за устройства и
примеры вопросов: по ней нейросеть узнаёт вопрос, расслышанный с ошибками,
исправляет его, и answer спрашивают ещё раз. Ошибка в дополнении пишется в лог, а фраза
разбирается как обычно.

Необязательная функция start(notify) вызывается один раз при запуске сервера.
notify(text) отправляет администратору сообщение в Telegram: True — ушло, False —
бот не настроен или нет связи. Ждать в start нельзя: долгое — в своём потоке.
"""

import importlib.util
import os
import sys
import time
from datetime import datetime

_loaded: list[tuple[str, object]] = []


def load(folder: str) -> list[str]:
    """Подключить всё из папки; имена удачно подключённых."""
    _loaded.clear()
    for entry in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        path = os.path.join(folder, entry)
        name = entry.removesuffix(".py")
        if os.path.isdir(path):
            path = os.path.join(path, "__init__.py")
            if not os.path.isfile(path):
                continue
        elif not entry.endswith(".py"):
            continue
        if not name.isidentifier():
            continue
        module = f"sfera_plugin_{name}"
        try:
            spec = importlib.util.spec_from_file_location(
                module, path, submodule_search_locations=[os.path.dirname(path)] if path.endswith("__init__.py") else None)
            m = importlib.util.module_from_spec(spec)
            sys.modules[module] = m  # для импортов внутри папки: from . import …
            spec.loader.exec_module(m)
            if not callable(getattr(m, "answer", None)):
                raise TypeError("нет функции answer(text, now)")
            _loaded.append((name, m))
        except Exception as e:
            sys.modules.pop(module, None)
            print(f"[SFERA] дополнение «{name}» не подключено: {type(e).__name__}: {e}", flush=True)
    if _loaded:
        print(f"[SFERA] дополнения: {', '.join(n for n, _ in _loaded)}", flush=True)
    return [n for n, _ in _loaded]


def start(notify) -> None:
    for name, m in _loaded:
        if callable(getattr(m, "start", None)):
            try:
                m.start(notify)
            except Exception as e:
                print(f"[SFERA] дополнение «{name}», запуск: {type(e).__name__}: {e}", flush=True)


def about() -> str:
    """Описания дополнений для нейросети."""
    return "\n\n".join(str(m.ABOUT).strip() for _, m in _loaded if getattr(m, "ABOUT", None))


def answer(text: str, now: datetime) -> str | None:
    for name, m in _loaded:
        t0 = time.time()
        try:
            reply = m.answer(text, now)
        except Exception as e:
            print(f"[SFERA] дополнение «{name}»: {type(e).__name__}: {e}", flush=True)
            continue
        if reply:
            print(f"[SFERA] ответило дополнение «{name}», {int((time.time() - t0) * 1000)} мс", flush=True)
            return str(reply)
    return None
