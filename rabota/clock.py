"""Часы сайта: единственный источник «сейчас» для кода и для SQL.

В работе это настоящее время UTC. Тесты подменяют источник через `set_source`, чтобы сроки жизни вакансий,
свежесть и выдача считались от зафиксированной даты, а не от дня запуска тестов.

В SQL время доступно функцией `site_now()` (строка `YYYY-MM-DDTHH:MM:SS` в UTC); её регистрирует `register`
на каждом соединении, через которое идут запросы выдачи.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime


def _real_now() -> datetime:
    return datetime.now(UTC)


_source: Callable[[], datetime] = _real_now


def now() -> datetime:
    """Текущее время сайта, aware UTC."""
    return _source()


def set_source(source: Callable[[], datetime] | None) -> None:
    """Подменить источник времени; None возвращает настоящее время."""
    global _source
    _source = source or _real_now


def sql_now() -> str:
    return now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def register(conn: sqlite3.Connection) -> None:
    """Функция site_now() для SQL. Значение постоянно в пределах одного запроса, как у 'now' в SQLite."""
    conn.create_function("site_now", 0, sql_now, deterministic=True)
