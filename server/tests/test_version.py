"""Версия сервера совпадает с файлом VERSION в корне репозитория."""

import os

from sfera_server import __version__

ROOT_VERSION = os.path.join(os.path.dirname(__file__), "..", "..", "VERSION")


def test_version_matches_repo():
    with open(ROOT_VERSION, encoding="utf-8") as f:
        assert __version__ == f.read().strip(), "обновите sfera_server/__init__.py вместе с VERSION"
