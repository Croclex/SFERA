"""Тесты не ходят в сеть: город для колонки ищется в фоне при опросе /v1/board."""

import pytest

from sfera_server import weather


@pytest.fixture(autouse=True)
def no_background_geocode(monkeypatch, request):
    if request.node.name != "test_board_gets_home_city":
        monkeypatch.setattr(weather, "home", lambda city: None)
