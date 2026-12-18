"""Общие настройки тестов. Выполняется до импорта пакета rabota."""
from __future__ import annotations

import os

# Тесты выдачи используют разные города, поэтому ограничение по городам в них снято.
# Само условие проверяется отдельным тестом через queries.city_scope_sql.
os.environ.setdefault("SERVICE_CITIES", "Донецк,Макеевка,Горловка,Мариуполь,Ясиноватая,Енакиево,Харцызск,Москва")
# Страницы вакансий hh в тестах не запрашиваем (сети нет); тесты подробного режима включают его явно.
os.environ.setdefault("HH_DETAIL", "0")

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

# «Сейчас» для всех тестов. Фикстуры и ожидания написаны от этой даты, поэтому срок жизни вакансий,
# свежесть и выдача не должны зависеть от дня, в который запущены тесты.
TEST_NOW = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)


def _frozen() -> datetime:
    return TEST_NOW


def pytest_configure(config: pytest.Config) -> None:
    """Часы сайта (rabota.clock) стоят на TEST_NOW с начала сессии: и для фикстур модулей, и для тестов."""
    from rabota import clock

    clock.set_source(_frozen)


@pytest.fixture(autouse=True)
def _site_clock() -> Iterator[None]:
    """Тест может переставить часы через clock.set_source; после него они снова стоят на TEST_NOW."""
    from rabota import clock

    clock.set_source(_frozen)
    yield
    clock.set_source(_frozen)
