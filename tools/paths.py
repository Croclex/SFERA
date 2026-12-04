"""Где лежат данные для обучения модели (без зависимостей, импортируют все инструменты).

  ml/datasets/  — аудиодатасеты: dataset/ (первые записи), dataset_synth/,
                  dataset_replay/, dataset_live/ (проверочный набор), dataset_voice*/,
                  dataset_triggers*/, dataset_upload*/ (папки для загрузки в Edge Impulse)
  ml/synth/     — исходники синтеза (raw/) и логи
  ml/exports/   — архивы Arduino library из Edge Impulse (модель распакована в lib/)

Всё это в git не входит (.gitignore).
"""

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "ml", "datasets")
SYNTH = os.path.join(ROOT, "ml", "synth")
EXPORTS = os.path.join(ROOT, "ml", "exports")


def data(*parts: str) -> str:
    """Путь внутри ml/datasets/."""
    return os.path.join(DATA, *parts)
