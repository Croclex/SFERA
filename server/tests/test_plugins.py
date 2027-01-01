"""Дополнения из папки server/plugins."""

from datetime import datetime

import pytest

from sfera_server import app as server
from sfera_server import plugins
from sfera_server.dialog import Dialog

NOW = datetime(2026, 12, 30, 14, 30)


@pytest.fixture
def folder(tmp_path):
    yield tmp_path
    plugins._loaded.clear()


def test_file_and_package(folder):
    (folder / "cat.py").write_text("def answer(text, now):\n    return 'Кот спит.' if 'кот' in text else None\n")
    (folder / "dog").mkdir()
    (folder / "dog" / "words.py").write_text("SAY = 'Пёс гуляет.'\n")
    (folder / "dog" / "__init__.py").write_text(
        "from .words import SAY\ndef answer(text, now):\n    return SAY if 'пёс' in text else None\n")
    (folder / "README.md").write_text("не код")
    (folder / "empty").mkdir()
    assert plugins.load(str(folder)) == ["cat", "dog"]
    assert plugins.answer("где кот", NOW) == "Кот спит."
    assert plugins.answer("где пёс", NOW) == "Пёс гуляет."
    assert plugins.answer("сколько времени", NOW) is None


def test_broken_does_not_hurt(folder):
    (folder / "a.py").write_text("def answer(text, now):\n    raise ValueError('сломалось')\n")
    (folder / "b.py").write_text("это не питон\n")
    (folder / "c.py").write_text("X = 1\n")
    (folder / "d.py").write_text("def answer(text, now):\n    return 'Я тут.'\n")
    assert plugins.load(str(folder)) == ["a", "d"]
    assert plugins.answer("ау", NOW) == "Я тут."


def test_no_folder():
    assert plugins.load("/нет/такой/папки") == []


def test_before_rules(folder, monkeypatch):
    monkeypatch.setattr(server, "DIALOG", Dialog(300, 6))
    (folder / "home.py").write_text("def answer(text, now):\n    return 'Дома тепло.' if 'дома' in text else None\n")
    plugins.load(str(folder))
    parsed, _ = server.understand("какая температура дома")
    assert (parsed.intent, parsed.slots) == ("answer", {"answer": "Дома тепло."})
    assert server.understand("который час")[0].intent == "time"


def test_llm_fixes_misheard(folder, monkeypatch):
    from sfera_server import llm
    (folder / "cat.py").write_text(
        "ABOUT = 'Кот Барсик. Вопросы: «Где кот?».'\ndef answer(text, now):\n    return 'Кот спит.' if 'кот' in text.split() else None\n")
    monkeypatch.setattr(server, "DIALOG", Dialog(300, 6))
    assert "own:" not in llm.system(NOW)
    plugins.load(str(folder))
    assert "Кот Барсик" in llm.system(NOW) and "own:" in llm.system(NOW)
    query = {"q": "где кот"}
    monkeypatch.setattr(server, "ask_llm", lambda text, timing: llm.to_parsed({"intent": "own", "query": query["q"]}, NOW))
    parsed, _ = server.understand("где код")
    assert (parsed.intent, parsed.slots) == ("answer", {"answer": "Кот спит."})
    query["q"] = "где собака"  # дополнение не узнало и исправленную
    assert server.understand("где код")[0].intent == "none"


def test_start_gets_notify(folder):
    (folder / "a.py").write_text("def answer(text, now):\n    return None\ndef start(notify):\n    raise ValueError('сломалось')\n")
    (folder / "b.py").write_text("def answer(text, now):\n    return None\ndef start(notify):\n    notify('Кот проснулся.')\n")
    (folder / "c.py").write_text("def answer(text, now):\n    return None\n")
    plugins.load(str(folder))
    sent = []
    plugins.start(sent.append)
    assert sent == ["Кот проснулся."]
